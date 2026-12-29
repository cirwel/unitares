"""Tests for scripts/ops/deploy-tree-lock and deploy-lib.sh integration."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
LOCK_BIN = ROOT / "scripts" / "ops" / "deploy-tree-lock"


def _load_lock_module():
    loader = importlib.machinery.SourceFileLoader("deploy_tree_lock_mod", str(LOCK_BIN))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[loader.name] = mod
    loader.exec_module(mod)
    return mod


def _git(repo: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
        env=env,
    ).stdout.strip()


def _make_deploy_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    _git(root, "init", "-q", "-b", "master")
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("print('v1')\n", encoding="utf-8")
    script = root / "bin_tool.sh"
    script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    script.chmod(0o755)
    # Symlink tracked in git should not have its target chmodded.
    outside = root.parent / "external_target.txt"
    outside.write_text("keep writable\n", encoding="utf-8")
    outside.chmod(0o644)
    (root / "link.txt").symlink_to(outside)
    _git(root, "add", "src/app.py", "bin_tool.sh", "link.txt")
    _git(root, "commit", "-qm", "init")
    # Untracked live runtime files must remain writable after locking.
    (root / ".vigil_state").write_text("live state\n", encoding="utf-8")
    (root / "data" / "logs").mkdir(parents=True)
    (root / "data" / "logs" / "mcp.log").write_text("log line\n", encoding="utf-8")
    return root


def _run_lock(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(LOCK_BIN), *args],
        capture_output=True,
        text=True,
        env=env,
    )


def _unlock_for_cleanup(repo: Path, state: Path) -> None:
    env = {
        **os.environ,
        "DEPLOY_TREE_LOCK_DIRS": str(repo),
        "DEPLOY_TREE_LOCK_STATE": str(state),
    }
    _run_lock(env, "unlock")


def test_lock_unlock_status_blocks_atomic_save_and_preserves_runtime_files(tmp_path: Path):
    repo = _make_deploy_repo(tmp_path / "unitares-deploy")
    state = tmp_path / "state"
    env = {
        **os.environ,
        "DEPLOY_TREE_LOCK_DIRS": str(repo),
        "DEPLOY_TREE_LOCK_STATE": str(state),
    }
    try:
        # Initially writable -> status returns 1 (OPEN).
        st = _run_lock(env, "status")
        assert st.returncode == 1
        assert "OPEN" in st.stdout

        # Lock -> tracked regular files lose write bits; exec bit preserved; runtime + symlink target stay writable.
        lk = _run_lock(env, "lock")
        assert lk.returncode == 0
        assert stat.S_IMODE((repo / "src" / "app.py").lstat().st_mode) == 0o444
        assert stat.S_IMODE((repo / "bin_tool.sh").lstat().st_mode) == 0o555
        assert stat.S_IMODE((repo / ".vigil_state").lstat().st_mode) & 0o200
        assert stat.S_IMODE((repo / "data" / "logs" / "mcp.log").lstat().st_mode) & 0o200
        assert stat.S_IMODE((tmp_path / "external_target.txt").lstat().st_mode) & 0o200

        # Untracked runtime writes still succeed; tracked-file open-for-write fails with PermissionError.
        (repo / ".vigil_state").write_text("updated live state\n", encoding="utf-8")
        (repo / "data" / "logs" / "mcp.log").write_text("more logs\n", encoding="utf-8")
        with pytest.raises(PermissionError):
            (repo / "src" / "app.py").write_text("corrupted\n", encoding="utf-8")

        # On macOS (UF_IMMUTABLE), atomic-save rename replacement and unlink are also blocked!
        if hasattr(os, "chflags") and hasattr(stat, "UF_IMMUTABLE"):
            tmp_replacement = repo / "src" / ".app.py.tmp"
            tmp_replacement.write_text("atomic overwrite attempt\n", encoding="utf-8")
            with pytest.raises(PermissionError):
                os.replace(tmp_replacement, repo / "src" / "app.py")
            with pytest.raises(PermissionError):
                (repo / "src" / "app.py").unlink()
            tmp_replacement.unlink()

        st2 = _run_lock(env, "status")
        assert st2.returncode == 0
        assert "locked" in st2.stdout

        # Unlock restores owner write bit and clears UF_IMMUTABLE.
        ul = _run_lock(env, "unlock")
        assert ul.returncode == 0
        assert stat.S_IMODE((repo / "src" / "app.py").lstat().st_mode) == 0o644
        assert stat.S_IMODE((repo / "bin_tool.sh").lstat().st_mode) == 0o755
        assert _run_lock(env, "status").returncode == 1
    finally:
        _unlock_for_cleanup(repo, state)


def test_symlinked_parent_directory_never_touches_external_file(tmp_path: Path):
    repo = _make_deploy_repo(tmp_path / "deploy")
    state = tmp_path / "state"
    env = {
        **os.environ,
        "DEPLOY_TREE_LOCK_DIRS": str(repo),
        "DEPLOY_TREE_LOCK_STATE": str(state),
    }
    ext_dir = tmp_path / "external_dir"
    ext_dir.mkdir()
    ext_file = ext_dir / "app.py"
    ext_file.write_text("outside checkout\n", encoding="utf-8")
    ext_file.chmod(0o644)

    # Replace tracked `src/` directory with a symlink pointing outside the repo.
    shutil.rmtree(repo / "src")
    (repo / "src").symlink_to(ext_dir)
    try:
        assert _run_lock(env, "lock").returncode == 0
        # External file MUST stay untouched (writable, no UF_IMMUTABLE).
        assert stat.S_IMODE(ext_file.lstat().st_mode) == 0o644
        if hasattr(stat, "UF_IMMUTABLE"):
            assert not (getattr(ext_file.lstat(), "st_flags", 0) & stat.UF_IMMUTABLE)
        ext_file.write_text("still writable\n", encoding="utf-8")
    finally:
        _unlock_for_cleanup(repo, state)


def test_partial_unlock_failure_rolls_back_already_unlocked_files(tmp_path: Path, monkeypatch):
    repo = _make_deploy_repo(tmp_path / "deploy")
    state = tmp_path / "state"
    env = {
        **os.environ,
        "DEPLOY_TREE_LOCK_DIRS": str(repo),
        "DEPLOY_TREE_LOCK_STATE": str(state),
    }
    mod = _load_lock_module()
    try:
        assert _run_lock(env, "lock").returncode == 0
        monkeypatch.setenv("DEPLOY_TREE_LOCK_STATE", str(state))

        real_unlock = mod._unlock_one_file
        calls = {"n": 0}

        def flaky_unlock(path: Path) -> bool:
            calls["n"] += 1
            if calls["n"] == 2:
                raise PermissionError("simulated second-file unlock failure")
            return real_unlock(path)

        monkeypatch.setattr(mod, "_unlock_one_file", flaky_unlock)
        # Drive failure through cmd_unlock directly so `_set_tracked_writable`'s own
        # rollback block is exercised (not masked by cmd_run's outer exception handler).
        rc = mod.cmd_unlock([str(repo)], ttl=0)
        assert rc == 1
        # Both tracked files must be locked again (no half-unlocked tree left behind).
        assert _run_lock(env, "status").returncode == 0

        # Also test mid-file failure: chflags clears UF_IMMUTABLE, then chmod raises ->
        # the failing file itself must also have UF_IMMUTABLE restored on rollback.
        monkeypatch.setattr(mod, "_unlock_one_file", real_unlock)
        real_chmod = Path.chmod
        chmod_calls = {"n": 0}

        def flaky_chmod(self: Path, mode: int, *args, **kwargs):
            chmod_calls["n"] += 1
            if chmod_calls["n"] == 2:
                raise PermissionError("simulated chmod failure after chflags clear")
            return real_chmod(self, mode, *args, **kwargs)

        monkeypatch.setattr(Path, "chmod", flaky_chmod)
        rc2 = mod.cmd_unlock([str(repo)], ttl=0)
        assert rc2 == 1
        monkeypatch.setattr(Path, "chmod", real_chmod)
        assert _run_lock(env, "status").returncode == 0
    finally:
        _unlock_for_cleanup(repo, state)


def test_run_unlocks_for_command_and_relocks_on_success_and_failure(tmp_path: Path):
    repo = _make_deploy_repo(tmp_path / "deploy")
    state = tmp_path / "state"
    env = {
        **os.environ,
        "DEPLOY_TREE_LOCK_DIRS": str(repo),
        "DEPLOY_TREE_LOCK_STATE": str(state),
    }
    try:
        assert _run_lock(env, "lock").returncode == 0

        # Successful run modifies tracked file and adds a new tracked file; both are relocked on exit.
        res = _run_lock(
            env,
            "run",
            str(repo),
            "--",
            sys.executable,
            "-c",
            (
                "from pathlib import Path; import subprocess; "
                f"r = Path({str(repo)!r}); "
                "(r / 'src' / 'app.py').write_text('v2\\n'); "
                "(r / 'src' / 'new.py').write_text('new\\n'); "
                "subprocess.run(['git', '-C', str(r), 'add', 'src/new.py'], check=True)"
            ),
        )
        assert res.returncode == 0
        assert (repo / "src" / "app.py").read_text(encoding="utf-8") == "v2\n"
        assert stat.S_IMODE((repo / "src" / "app.py").lstat().st_mode) == 0o444
        assert stat.S_IMODE((repo / "src" / "new.py").lstat().st_mode) == 0o444

        # Failed command still propagates child exit code AND relocks the tree.
        fail = _run_lock(
            env,
            "run",
            str(repo),
            "--",
            sys.executable,
            "-c",
            f"from pathlib import Path; Path({str(repo / 'src' / 'app.py')!r}).write_text('v3\\n'); raise SystemExit(17)",
        )
        assert fail.returncode == 17
        assert stat.S_IMODE((repo / "src" / "app.py").lstat().st_mode) == 0o444
        assert _run_lock(env, "status").returncode == 0
    finally:
        _unlock_for_cleanup(repo, state)


def test_heal_relocks_stale_lease(tmp_path: Path):
    repo = _make_deploy_repo(tmp_path / "deploy")
    state = tmp_path / "state"
    env = {
        **os.environ,
        "DEPLOY_TREE_LOCK_DIRS": str(repo),
        "DEPLOY_TREE_LOCK_STATE": str(state),
    }
    try:
        state.mkdir(parents=True)
        assert _run_lock(env, "unlock", "--ttl", "0").returncode == 0
        mutex = next(state.glob("*.mutex"))
        key = mutex.name[:-len(".mutex")]
        dead_lease = state / f"{key}.run.999999"
        dead_lease.write_text("999999\n0\n", encoding="utf-8")

        healed = _run_lock(env, "heal")
        assert healed.returncode == 0
        assert "relocked" in healed.stdout
        assert not dead_lease.exists()
        assert _run_lock(env, "status").returncode == 0
    finally:
        _unlock_for_cleanup(repo, state)


def test_empty_default_trees_returns_usage_error_and_generic_state_dir(tmp_path: Path, monkeypatch):
    env = {k: v for k, v in os.environ.items() if k not in {"DEPLOY_TREE_LOCK_DIRS", "DEPLOY_TREE_LOCK_STATE"}}
    for cmd in ("status", "lock", "unlock", "heal"):
        res = _run_lock(env, cmd)
        assert res.returncode == 64
        assert "DEPLOY_TREE_LOCK_DIRS" in res.stderr

    mod = _load_lock_module()
    monkeypatch.delenv("DEPLOY_TREE_LOCK_STATE", raising=False)
    assert mod.state_dir().parts[-3:] == ("state", "unitares", "deploy-tree-lock")


def test_enotsup_chflags_fallback_agrees_between_lock_and_status(tmp_path: Path, monkeypatch):
    repo = _make_deploy_repo(tmp_path / "deploy")
    state = tmp_path / "state"
    mod = _load_lock_module()
    monkeypatch.setenv("DEPLOY_TREE_LOCK_DIRS", str(repo))
    monkeypatch.setenv("DEPLOY_TREE_LOCK_STATE", str(state))
    monkeypatch.setattr(mod, "_HAS_UF_IMMUTABLE", True)

    import errno as _errno

    def fake_chflags_enotsup(_path: str, _flags: int) -> None:
        raise OSError(_errno.ENOTSUP, "Operation not supported")

    monkeypatch.setattr(mod.os, "chflags", fake_chflags_enotsup, raising=False)
    try:
        assert mod.main(["lock"]) == 0
        assert mod.main(["status"]) == 0
        assert mod.main(["heal"]) == 0
    finally:
        mod.main(["unlock"])


def test_run_holds_lease_during_checkout_creation(tmp_path: Path):
    target = tmp_path / "fresh-checkout"
    state = tmp_path / "state"
    env = {
        **os.environ,
        "DEPLOY_TREE_LOCK_DIRS": str(target),
        "DEPLOY_TREE_LOCK_STATE": str(state),
    }
    try:
        # Command creates git checkout inside `run` and checks that a lease exists while running.
        res = _run_lock(
            env,
            "run",
            str(target),
            "--",
            sys.executable,
            "-c",
            (
                "from pathlib import Path; import subprocess; "
                f"s = Path({str(state)!r}); "
                "assert list(s.glob('*.run.*')), 'lease missing during creation'; "
                f"r = Path({str(target)!r}); r.mkdir(); "
                "subprocess.run(['git', '-C', str(r), 'init', '-q', '-b', 'master'], check=True); "
                "(r / 'a.txt').write_text('hello\\n'); "
                "subprocess.run(['git', '-C', str(r), 'add', 'a.txt'], check=True)"
            ),
        )
        assert res.returncode == 0, res.stderr
        # After creation run exits, tracked file is locked and lease is removed.
        assert _run_lock(env, "status").returncode == 0
        assert list(state.glob("*.run.*")) == []
    finally:
        _unlock_for_cleanup(target, state)


def test_lock_refuses_under_live_deploy_lease_and_manual_unlock_lease_survives_heal(tmp_path: Path):
    repo = _make_deploy_repo(tmp_path / "deploy")
    state = tmp_path / "state"
    env = {
        **os.environ,
        "DEPLOY_TREE_LOCK_DIRS": str(repo),
        "DEPLOY_TREE_LOCK_STATE": str(state),
    }
    try:
        # Manual unlock writes a lease that prevents `heal` from immediately revoking it.
        ul = _run_lock(env, "unlock", "--ttl", "300")
        assert ul.returncode == 0
        healed = _run_lock(env, "heal")
        assert healed.returncode == 0
        assert "busy" in healed.stdout
        assert _run_lock(env, "status").returncode == 1

        # Explicit `lock` clears the manual lease and relocks the tree.
        lk = _run_lock(env, "lock")
        assert lk.returncode == 0
        assert _run_lock(env, "status").returncode == 0

        # Active `run` deploy lease causes `lock` to refuse mid-deploy.
        res = _run_lock(
            env,
            "run",
            str(repo),
            "--",
            sys.executable,
            "-c",
            (
                "import os, subprocess, sys; "
                f"r = subprocess.run([sys.executable, {str(LOCK_BIN)!r}, 'lock'], capture_output=True, text=True); "
                "assert r.returncode == 1, f'expected refusal, got {r.returncode}: {r.stdout} {r.stderr}'; "
                "assert 'live deploy lease' in r.stderr"
            ),
        )
        assert res.returncode == 0, res.stderr
        assert _run_lock(env, "status").returncode == 0
    finally:
        _unlock_for_cleanup(repo, state)


def test_status_any_locked_detects_partially_locked_tree_and_unlock_writes_lease_first(tmp_path: Path, monkeypatch):
    repo = _make_deploy_repo(tmp_path / "deploy")
    state = tmp_path / "state"
    env = {
        **os.environ,
        "DEPLOY_TREE_LOCK_DIRS": str(repo),
        "DEPLOY_TREE_LOCK_STATE": str(state),
    }
    mod = _load_lock_module()
    try:
        # Fully unlocked -> --any-locked exits 3 (distinct from Python crash exit 1).
        st_ul = _run_lock(env, "status", "--any-locked", str(repo))
        assert st_ul.returncode == 3
        assert "unlocked" in st_ul.stdout

        # Nonzero `ps` exit must fail closed (treat existing PID as live lock holder),
        # while PermissionError (different user's recycled PID) must return False.
        monkeypatch.setattr(
            mod.subprocess,
            "run",
            lambda *a, **kw: subprocess.CompletedProcess(a[0], 1, "", "ps error"),
        )
        assert mod._pid_is_live_lock_holder(os.getpid()) is True
        monkeypatch.setattr(mod.os, "kill", lambda *_a, **_kw: (_ for _ in ()).throw(PermissionError("EPERM")))
        assert mod._pid_is_live_lock_holder(os.getpid()) is False
        monkeypatch.undo()

        # _boot_time_epoch must work on macOS even when /usr/sbin is absent from PATH.
        monkeypatch.setenv("PATH", "/usr/bin:/bin")
        assert mod._boot_time_epoch() > 0
        monkeypatch.undo()

        # Lease from a prior host boot must be rejected on PGID fallback even when
        # the group leader started right now (matching lease_ts), while the same
        # lease with the current host boot epoch counts as live.
        state.mkdir(parents=True, exist_ok=True)
        leader = subprocess.Popen(["sleep", "30"], start_new_session=True)
        try:
            now_ts = int(__import__("time").time())
            cur_boot = mod._boot_time_epoch()
            assert cur_boot > 0
            monkeypatch.setattr(mod, "_pid_is_live_lock_holder", lambda _p, **_kw: False)
            cur_lease = state / f"{mod._tree_key(repo)}.run.999998"
            cur_lease.write_text(f"999998\n{now_ts}\n{leader.pid}\n{cur_boot}\n", encoding="utf-8")
            assert mod._other_live_leases(state, mod._tree_key(repo), ignore_pid=None) is True
            # status --any-locked reports active leases (exit 0) so deploy-lib acquires its own lease.
            st_leased = _run_lock(env, "status", "--any-locked", str(repo))
            assert st_leased.returncode == 0
            assert "leased" in st_leased.stdout
            cur_lease.unlink()

            prior_lease = state / f"{mod._tree_key(repo)}.run.999999"
            prior_lease.write_text(f"999999\n{now_ts}\n{leader.pid}\n1000\n", encoding="utf-8")
            assert mod._other_live_leases(state, mod._tree_key(repo), ignore_pid=None) is False
            assert not prior_lease.exists()
            monkeypatch.undo()
        finally:
            leader.terminate()
            leader.wait(timeout=5)

        # Wrapper PID started AFTER lease_ts + 30 must be rejected as a recycled PID.
        monkeypatch.setattr(
            mod.subprocess,
            "run",
            lambda *a, **kw: subprocess.CompletedProcess(
                a[0], 0, f"{os.getuid()} 00:05 python3 deploy-tree-lock run x -- true\n", ""
            ),
        )
        assert mod._pid_is_live_lock_holder(os.getpid(), lease_ts=1000, recorded_boot=1000) is False
        monkeypatch.undo()

        # Unsearchable tracked subdir or checkout root must fail closed (never silently report locked/unlocked).
        if os.geteuid() != 0:
            (repo / "src").chmod(0o000)
            try:
                assert _run_lock(env, "lock", str(repo)).returncode == 1
                assert _run_lock(env, "status", str(repo)).returncode == 1
                assert _run_lock(env, "status", "--any-locked", str(repo)).returncode == 2
            finally:
                (repo / "src").chmod(0o755)

            repo.chmod(0o000)
            try:
                assert _run_lock(env, "lock", str(repo)).returncode == 1
                assert _run_lock(env, "status", str(repo)).returncode == 1
                assert _run_lock(env, "status", "--any-locked", str(repo)).returncode == 2
                assert _run_lock(env, "heal", str(repo)).returncode == 1
            finally:
                repo.chmod(0o755)

        # Lock only ONE tracked file (partially locked tree): normal `status` exits 1 (OPEN),
        # while `status --any-locked` exits 0 so legacy deploy-lib compatibility guard still refuses!
        assert mod._lock_one_file(repo / "src" / "app.py") is True
        assert _run_lock(env, "status", str(repo)).returncode == 1
        assert _run_lock(env, "status", "--any-locked", str(repo)).returncode == 0

        # Lock full tree, then fail lease write before unlock -> tree must remain fully locked!
        assert _run_lock(env, "lock").returncode == 0
        monkeypatch.setenv("DEPLOY_TREE_LOCK_STATE", str(state))
        real_write_text = Path.write_text

        def fail_manual_lease_write(self: Path, *args, **kwargs):
            if ".manual." in self.name:
                raise OSError("simulated ENOSPC writing manual lease")
            return real_write_text(self, *args, **kwargs)

        monkeypatch.setattr(Path, "write_text", fail_manual_lease_write)
        assert mod.cmd_unlock([str(repo)], ttl=300) == 1
        monkeypatch.setattr(Path, "write_text", real_write_text)
        assert _run_lock(env, "status").returncode == 0

        # Single file failing to lock must NOT skip locking the remaining tracked files.
        assert _run_lock(env, "unlock", "--ttl", "0").returncode == 0
        real_lock_one = mod._lock_one_file
        lock_calls = {"n": 0}

        def flaky_lock_first(path: Path) -> bool:
            lock_calls["n"] += 1
            if lock_calls["n"] == 1:
                raise PermissionError("simulated EPERM on first file")
            return real_lock_one(path)

        monkeypatch.setattr(mod, "_lock_one_file", flaky_lock_first)
        assert mod.cmd_lock([str(repo)]) == 1
        monkeypatch.setattr(mod, "_lock_one_file", real_lock_one)
        # Second tracked file was still locked despite the first file failing!
        assert _run_lock(env, "status", "--any-locked", str(repo)).returncode == 0

        # Trampoline runs under `python -I` so a cwd `signal.py` never shadows stdlib.
        shadow_dir = tmp_path / "shadow_cwd"
        shadow_dir.mkdir()
        (shadow_dir / "signal.py").write_text("raise RuntimeError('shadowed stdlib signal')\n", encoding="utf-8")
        res = subprocess.run(
            [sys.executable, str(LOCK_BIN), "run", str(repo), "--", sys.executable, "-c", "print('ok')"],
            cwd=str(shadow_dir),
            capture_output=True,
            text=True,
            env=env,
        )
        assert res.returncode == 0
        assert res.stdout.strip() == "ok"
    finally:
        _unlock_for_cleanup(repo, state)


def test_sigterm_terminates_descendants_before_relocking(tmp_path: Path):
    import signal as _signal
    import time as _time

    repo = _make_deploy_repo(tmp_path / "deploy")
    state = tmp_path / "state"
    pid_file = tmp_path / "grandchild.pid"
    env = {
        **os.environ,
        "DEPLOY_TREE_LOCK_DIRS": str(repo),
        "DEPLOY_TREE_LOCK_STATE": str(state),
    }
    try:
        assert _run_lock(env, "lock").returncode == 0
        proc = subprocess.Popen(
            [
                sys.executable,
                str(LOCK_BIN),
                "run",
                str(repo),
                "--",
                "sh",
                "-c",
                f'sleep 30 & echo $! > "{pid_file}"; wait',
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = _time.monotonic() + 5.0
        while not pid_file.is_file() and _time.monotonic() < deadline:
            _time.sleep(0.05)
        assert pid_file.is_file(), "grandchild pidfile was never created"
        grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())

        proc.send_signal(_signal.SIGTERM)
        rc = proc.wait(timeout=10)
        assert rc == -_signal.SIGTERM

        # Grandchild must already be gone before deploy-tree-lock exited & relocked!
        with pytest.raises(ProcessLookupError):
            os.kill(grandchild_pid, 0)
        assert _run_lock(env, "status").returncode == 0

        # Inherited GIT_DIR pointing at another repo with a DIFFERENT tracked index
        # must NOT hijack `_tracked_files`.
        other_repo = tmp_path / "other_repo"
        other_repo.mkdir()
        _git(other_repo, "init", "-q", "-b", "master")
        (other_repo / "unrelated.txt").write_text("other\n", encoding="utf-8")
        _git(other_repo, "add", "unrelated.txt")
        _git(other_repo, "commit", "-qm", "other")
        hijack_env = {**env, "GIT_DIR": str(other_repo / ".git")}
        # With repo locked, status must see repo's 2 tracked files (not 0 from other_repo)
        # and unlock must actually unlock repo's tracked files.
        st_h = _run_lock(hijack_env, "status", str(repo))
        assert st_h.returncode == 0
        assert "(2 tracked)" in st_h.stdout
        assert _run_lock(hijack_env, "unlock", "--ttl", "0", str(repo)).returncode == 0
        assert _run_lock(env, "status", str(repo)).returncode == 1
    finally:
        _unlock_for_cleanup(repo, state)


def test_any_locked_detects_writable_mode_with_immutable_flag_and_heal_respects_surviving_child_pgid(tmp_path: Path):
    import signal as _signal
    import time as _time

    repo = _make_deploy_repo(tmp_path / "deploy")
    state = tmp_path / "state"
    env = {
        **os.environ,
        "DEPLOY_TREE_LOCK_DIRS": str(repo),
        "DEPLOY_TREE_LOCK_STATE": str(state),
    }
    try:
        # Writable mode (0644) + UF_IMMUTABLE must STILL be detected by `status --any-locked`.
        if hasattr(os, "chflags") and hasattr(stat, "UF_IMMUTABLE"):
            app_file = repo / "src" / "app.py"
            app_file.chmod(0o644)
            os.chflags(str(app_file), stat.UF_IMMUTABLE)
            try:
                assert _run_lock(env, "status", "--any-locked", str(repo)).returncode == 0
            finally:
                os.chflags(str(app_file), 0)

        # Wrapper SIGKILL leaves child process group alive: `heal` must treat lease as busy!
        pid_file = tmp_path / "survivor.pid"
        proc = subprocess.Popen(
            [
                sys.executable,
                str(LOCK_BIN),
                "run",
                str(repo),
                "--",
                "sh",
                "-c",
                f'echo $$ > "{pid_file}"; sleep 30',
            ],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        deadline = _time.monotonic() + 5.0
        while not pid_file.is_file() and _time.monotonic() < deadline:
            _time.sleep(0.05)
        assert pid_file.is_file()
        child_pgid = int(pid_file.read_text(encoding="utf-8").strip())
        # Give the wrapper a moment to record child_pgid in the lease file, then SIGKILL wrapper.
        _time.sleep(0.15)
        proc.kill()
        proc.wait(timeout=5)
        try:
            healed = _run_lock(env, "heal")
            assert healed.returncode == 0
            assert "busy" in healed.stdout
            assert _run_lock(env, "status").returncode == 1
        finally:
            try:
                os.killpg(child_pgid, _signal.SIGKILL)
            except OSError:
                pass
            _time.sleep(0.1)
        # Once the surviving child process group exits, heal relocks cleanly.
        healed2 = _run_lock(env, "heal")
        assert healed2.returncode == 0
        assert "relocked" in healed2.stdout
        assert _run_lock(env, "status").returncode == 0

        # Explicit missing or non-git paths return non-zero on lock/unlock/status.
        missing_path = tmp_path / "no-such-checkout"
        non_git_dir = tmp_path / "plain-dir"
        non_git_dir.mkdir()
        for bad_target in (missing_path, non_git_dir):
            assert _run_lock(env, "lock", str(bad_target)).returncode == 1
            assert _run_lock(env, "unlock", str(bad_target)).returncode == 1
            assert _run_lock(env, "status", str(bad_target)).returncode == 1
    finally:
        _unlock_for_cleanup(repo, state)


def test_deploy_lib_bundled_lock_preserves_unlocked_trees_and_handles_locked_trees(tmp_path: Path):
    origin = tmp_path / "origin.git"
    source = tmp_path / "source"
    deploy = tmp_path / "deploy"
    fake_home = tmp_path / "fake-home"
    fake_home.mkdir()
    state = tmp_path / "state"
    lib = ROOT / "scripts" / "ops" / "deploy-lib.sh"

    _git(tmp_path, "init", "--bare", "-q", str(origin))
    source.mkdir()
    _git(source, "init", "-q", "-b", "master")
    (source / "app.py").write_text("v1\n", encoding="utf-8")
    _git(source, "add", "app.py")
    _git(source, "commit", "-qm", "v1")
    _git(source, "remote", "add", "origin", str(origin))
    _git(source, "push", "-q", "-u", "origin", "master")
    _git(source, "checkout", "-qb", "dev")
    _git(source, "worktree", "add", "-q", "--detach", str(deploy), "origin/master")

    env = {k: v for k, v in os.environ.items() if k != "UNITARES_DEPLOY_TREE_LOCK"}
    env.update({
        "HOME": str(fake_home),
        "DEPLOY_TREE_LOCK_DIRS": str(deploy),
        "DEPLOY_TREE_LOCK_STATE": str(state),
    })
    try:
        # 1) Unlocked tree with no user-bin deploy-tree-lock stays unlocked after deploy_lib_ff_worktree.
        (source / "app.py").write_text("v2\n", encoding="utf-8")
        _git(source, "add", "app.py")
        _git(source, "commit", "-qm", "v2")
        _git(source, "push", "-q", "origin", "HEAD:master")
        r1 = subprocess.run(
            ["bash", "-c", f'set -euo pipefail; . "{lib}"; deploy_lib_ff_worktree t "{source}" "{deploy}" --detach'],
            capture_output=True,
            text=True,
            env=env,
        )
        assert r1.returncode == 0, r1.stderr + r1.stdout
        assert (deploy / "app.py").read_text(encoding="utf-8") == "v2\n"
        assert _run_lock(env, "status", "--any-locked", str(deploy)).returncode == 3

        # 2) Once the operator locks the tree via bundled scripts/ops/deploy-tree-lock,
        # deploy_lib_ff_worktree automatically unlocks, fast-forwards, and relocks it!
        assert _run_lock(env, "lock", str(deploy)).returncode == 0
        (source / "app.py").write_text("v3\n", encoding="utf-8")
        _git(source, "add", "app.py")
        _git(source, "commit", "-qm", "v3")
        _git(source, "push", "-q", "origin", "HEAD:master")
        r2 = subprocess.run(
            ["bash", "-c", f'set -euo pipefail; . "{lib}"; deploy_lib_ff_worktree t "{source}" "{deploy}" --detach'],
            capture_output=True,
            text=True,
            env=env,
        )
        assert r2.returncode == 0, r2.stderr + r2.stdout
        assert (deploy / "app.py").read_text(encoding="utf-8") == "v3\n"
        assert _run_lock(env, "status", str(deploy)).returncode == 0
    finally:
        _unlock_for_cleanup(deploy, state)
