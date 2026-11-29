"""Tests for scripts/dev/preflight.py, test-cache.sh --has-pass, and pre-push hooks."""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
PREFLIGHT_PATH = ROOT / "scripts" / "dev" / "preflight.py"
TEST_CACHE_SH = ROOT / "scripts" / "dev" / "test-cache.sh"
PRE_PUSH_SH = ROOT / "scripts" / "git-hooks" / "pre-push-local.sh"
INSTALL_HOOKS_SH = ROOT / "scripts" / "ops" / "install_git_hooks.sh"

_spec = importlib.util.spec_from_file_location("preflight", PREFLIGHT_PATH)
pf = importlib.util.module_from_spec(_spec)
sys.modules["preflight"] = pf
_spec.loader.exec_module(pf)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


@pytest.fixture
def temp_git_repo(tmp_path):
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q", "-b", "master")
    _git(r, "config", "user.email", "t@example.invalid")
    _git(r, "config", "user.name", "t")
    (r / "README.md").write_text("# Demo\n")
    (r / "src").mkdir()
    (r / "src" / "app.py").write_text("def real_helper():\n    return 1\n")
    _git(r, "add", ".")
    _git(r, "commit", "-q", "-m", "initial")
    base_sha = _git(r, "rev-parse", "HEAD")
    _git(r, "update-ref", "refs/remotes/origin/master", base_sha)
    return r, base_sha


def test_resolve_changed_paths_pre_push_stdin_and_deletions(temp_git_repo):
    repo, base_sha = temp_git_repo
    _git(repo, "checkout", "-q", "-b", "feat/docs")
    (repo / "docs").mkdir()
    (repo / "docs" / "NEW.md").write_text("# New\n")
    _git(repo, "add", "docs/NEW.md")
    _git(repo, "commit", "-q", "-m", "add doc")
    c1 = _git(repo, "rev-parse", "HEAD")

    (repo / "README.md").write_text("# Updated\n")
    _git(repo, "commit", "-qam", "edit readme")
    c2 = _git(repo, "rev-parse", "HEAD")

    zero = "0" * 40
    # 1) All-zero local sha (remote branch delete) is skipped cleanly.
    res_del = pf.resolve_changed_paths(repo, stdin_lines=[f"(delete) {zero} refs/heads/old {c1}"])
    assert res_del.paths == []

    # 2) New branch (all-zero remote sha) diffs merge-base(origin/master, lsha)..lsha.
    res_new = pf.resolve_changed_paths(repo, stdin_lines=[f"refs/heads/feat/docs {c2} refs/heads/feat/docs {zero}"])
    assert res_new.paths == ["README.md", "docs/NEW.md"]
    assert res_new.md_topology_changed is True
    assert res_new.md_added_or_renamed is True

    # 3) Existing remote sha diffs rsha..lsha directly (only README.md changed between c1 and c2).
    res_inc = pf.resolve_changed_paths(repo, stdin_lines=[f"refs/heads/feat/docs {c2} refs/heads/feat/docs {c1}"])
    assert res_inc.paths == ["README.md"]
    assert res_inc.md_topology_changed is False

    # 4) Default resolution uses merge-base(origin/master, HEAD)..HEAD.
    res_default = pf.resolve_changed_paths(repo)
    assert res_default.paths == ["README.md", "docs/NEW.md"]


@pytest.mark.parametrize("paths,expected", [
    ([], False),
    (["README.md", "AGENTS.md"], True),
    (["docs/guides/START_HERE.md", "papers/v6/main.tex", "CITATION.cff", "LICENSE"], True),
    (["skills/governance-lifecycle/SKILL.md", "skills/.attestations/governance-lifecycle/20261128.json", "commands/diagnose.md"], True),
    (["README.md", "src/mcp_server.py"], False),
    (["docs/sneaky_script.py"], False),
    (["pyproject.toml"], False),
])
def test_docs_only_query_classification(paths, expected):
    assert pf.is_docs_only_diff(paths) is expected
    rc = pf.main(["--docs-only-query", "--paths", *paths])
    assert rc == (0 if expected else 1)


def test_ghost_tool_post_filter_exempts_real_code_symbols_on_dev_ops_docs(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "worker.py").write_text("async def run_internal_step():\n    pass\n")
    (tmp_path / "elixir").mkdir()
    (tmp_path / "elixir" / "sup.ex").write_text("defmodule Sup do\n  defp restart_child_loop(), do: :ok\nend\n")
    (tmp_path / "agents" / "sdk").mkdir(parents=True)
    (tmp_path / "agents" / "sdk" / "client.py").write_text("def sdk_only_helper():\n    pass\n")

    raw_warnings = [
        "  docs/dev/ARCH.md:10: possible ghost tool `run_internal_step`",
        "  docs/operations/RUNBOOK.md:14: possible ghost tool `restart_child_loop`",
        "  AGENTS.md:22: possible ghost tool `len`",  # Python builtin
        "  docs/guides/GUIDE.md:30: possible ghost tool `sdk_only_helper`",  # agents/sdk is excluded!
        "  docs/dev/ARCH.md:40: possible ghost tool `totally_nonexistent_tool`",
        "  README.md:12: possible ghost tool `run_internal_step`",  # public storefront, not dev/ops!
    ]
    filtered = pf.filter_ghost_tool_warnings(raw_warnings, tmp_path)
    assert filtered == [
        "  docs/guides/GUIDE.md:30: possible ghost tool `sdk_only_helper`",
        "  docs/dev/ARCH.md:40: possible ghost tool `totally_nonexistent_tool`",
        "  README.md:12: possible ghost tool `run_internal_step`",
    ]


def test_doc_checks_catch_contract_version_drift_and_dead_refs_fast(tmp_path):
    # Copy minimal scripts/tests needed for pure AST version + scoped doc_health checks.
    (tmp_path / "PUBLISHED_VERSION").write_text("4.1.0\n")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "interface_contract.py").write_text('INTERFACE_CONTRACT_VERSION = "2.6.0"\n')
    (tmp_path / "docs" / "releases").mkdir(parents=True)
    (tmp_path / "docs" / "releases" / "4.1.0.md").write_text("# 4.1.0\nStatus: tagged\n")
    (tmp_path / "docs" / "INTERFACE_CONTRACT.md").write_text(
        "**Current contract:** `unitares.interface-contract.v1`, version `2.5.0`\n\n## 2.5.0 (2026-11-21)\n"
    )
    (tmp_path / "docs" / "guides").mkdir(parents=True)
    (tmp_path / "docs" / "guides" / "BAD.md").write_text(
        "See `src/does_not_exist.py` and the latest release v3.0.0.\n"
    )
    (tmp_path / "tests").mkdir()
    shutil.copy2(ROOT / "tests" / "test_doc_contract_versions.py", tmp_path / "tests" / "test_doc_contract_versions.py")
    (tmp_path / "scripts" / "diagnostics").mkdir(parents=True)
    shutil.copy2(ROOT / "scripts" / "diagnostics" / "check_doc_health.py", tmp_path / "scripts" / "diagnostics" / "check_doc_health.py")

    t0 = time.perf_counter()
    errors = pf.run_doc_checks(
        tmp_path,
        pf.DiffResolution(paths=["docs/INTERFACE_CONTRACT.md", "docs/guides/BAD.md"], md_added_or_renamed=False),
    )
    elapsed = time.perf_counter() - t0
    assert elapsed < 2.0
    joined = "\n".join(errors)
    assert "INTERFACE_CONTRACT_VERSION is 2.6.0" in joined
    assert "PUBLISHED_VERSION is 4.1.0" in joined
    assert "dead ref `src/does_not_exist.py`" in joined


def test_tool_surface_check_reports_headroom_and_contract_recovery_command(tmp_path, monkeypatch, capsys):
    # Fake progressive surface measurement + mismatched interface contract in-process.
    import scripts.diagnostics.tool_surface_cost as cost
    import src.interface_contract as ic
    import scripts.diagnostics.generate_tool_docs as gen_docs
    import scripts.dev.tool_edge_index as edge_idx

    monkeypatch.setenv("UNITARES_TOOL_ADVERTISEMENT", "full")
    monkeypatch.setattr(
        cost,
        "measure_profile",
        lambda mode, surface="mcp": SimpleNamespace(
            available=(os.environ.get("UNITARES_TOOL_ADVERTISEMENT") is None),
            total_bytes=42_100,
            reason=None,
        ),
    )
    live = {
        "version": "2.6.0",
        "surface_sha256": "new_surface",
        "capabilities": [
            {"name": "sync_state", "input_schema_sha256": "bbbbbbbbbbbbbbbb"},
            {"name": "start_session", "input_schema_sha256": "aaaaaaaaaaaaaaaa"},
        ],
    }
    committed = {
        "version": "2.6.0",
        "surface_sha256": "old_surface",
        "capabilities": [
            {"name": "sync_state", "input_schema_sha256": "1111111111111111"},
            {"name": "start_session", "input_schema_sha256": "aaaaaaaaaaaaaaaa"},
        ],
    }
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "interface-contract.v1.json").write_text(json.dumps(committed))
    monkeypatch.setattr(ic, "build_interface_contract", lambda: live)
    monkeypatch.setattr(gen_docs, "main", lambda argv=None: 0)
    monkeypatch.setattr(edge_idx, "main", lambda argv=None: 0)

    errors = pf.check_tool_surface_in_process(tmp_path)
    out = capsys.readouterr().out
    assert "progressive surface: 42,100 / 42,200 B (100 B headroom)" in out
    assert len(errors) == 1
    assert "sync_state (input_schema_sha256: 111111111111 -> bbbbbbbbbbbb)" in errors[0]
    assert 'python3 scripts/dev/prepare_interface_release.py --version 2.6.1 --summary "..."' in errors[0]
    # Restores caller's environment cleanly.
    assert os.environ.get("UNITARES_TOOL_ADVERTISEMENT") == "full"


def test_real_repo_docs_preflight_runs_under_two_seconds():
    t0 = time.perf_counter()
    proc = subprocess.run(
        [sys.executable, str(PREFLIGHT_PATH), "--paths", "README.md"],
        cwd=ROOT,
        text=True,
        capture_output=True,
    )
    elapsed = time.perf_counter() - t0
    assert proc.returncode == 0, proc.stderr + proc.stdout
    assert elapsed < 2.0, f"docs preflight took {elapsed:.2f}s (>= 2.0s)"


def test_test_cache_has_pass_detects_coverage_and_quick_entries(temp_git_repo):
    repo, _ = temp_git_repo
    (repo / "scripts" / "dev").mkdir(parents=True)
    shutil.copy2(TEST_CACHE_SH, repo / "scripts" / "dev" / "test-cache.sh")

    env = {**os.environ, "UNITARES_PYTHON": sys.executable}
    # No cache -> exits 1
    miss = subprocess.run(
        ["bash", "scripts/dev/test-cache.sh", "--has-pass"],
        cwd=repo,
        env=env,
        text=True,
        capture_output=True,
    )
    assert miss.returncode == 1

    # Populate a valid quick-profile cache entry using a fake test_cache_runner.py
    runner = repo / "scripts" / "dev" / "test_cache_runner.py"
    runner.write_text(
        "import argparse, pathlib\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--output'); p.add_argument('--cache-file')\n"
        "p.add_argument('--cache-format'); p.add_argument('--cache-label')\n"
        "p.add_argument('--lock-dir'); p.add_argument('cmd', nargs='*')\n"
        "a, _ = p.parse_known_args()\n"
        "cf = pathlib.Path(a.cache_file); cf.parent.mkdir(parents=True, exist_ok=True)\n"
        "cf.write_text(a.cache_format + '\\n1 passed in 0.01s\\n')\n"
        "import shutil; shutil.rmtree(a.lock_dir, ignore_errors=True)\n"
    )
    lock_dir = repo / ".tmp-lock"
    populate = subprocess.run(
        ["bash", "scripts/dev/test-cache.sh", "--quick"],
        cwd=repo,
        env={**env, "UNITARES_TEST_CACHE_LOCK_DIR": str(lock_dir)},
        text=True,
        capture_output=True,
    )
    assert populate.returncode == 0, populate.stderr + populate.stdout

    hit = subprocess.run(
        ["bash", "scripts/dev/test-cache.sh", "--has-pass"],
        cwd=repo,
        env=env,
        text=True,
        capture_output=True,
    )
    assert hit.returncode == 0
    assert "[test-cache] HIT" in hit.stdout and "profile quick" in hit.stdout


def test_install_git_hooks_and_pre_push_fast_exits(temp_git_repo):
    repo, base_sha = temp_git_repo
    (repo / "scripts" / "git-hooks").mkdir(parents=True)
    (repo / "scripts" / "ops").mkdir(parents=True)
    (repo / "scripts" / "dev").mkdir(parents=True)
    (repo / "scripts" / "git-hooks" / "pre-commit-combined").write_text("#!/bin/bash\nexit 0\n")
    shutil.copy2(PRE_PUSH_SH, repo / "scripts" / "git-hooks" / "pre-push-local.sh")
    shutil.copy2(INSTALL_HOOKS_SH, repo / "scripts" / "ops" / "install_git_hooks.sh")
    shutil.copy2(PREFLIGHT_PATH, repo / "scripts" / "dev" / "preflight.py")
    shutil.copy2(TEST_CACHE_SH, repo / "scripts" / "dev" / "test-cache.sh")

    # 1) Without fleet-ops stub -> installs into .git/hooks/pre-push with zero self-name tokens.
    res1 = subprocess.run(["bash", "scripts/ops/install_git_hooks.sh"], cwd=repo, text=True, capture_output=True)
    assert res1.returncode == 0, res1.stderr + res1.stdout
    pp = repo / ".git" / "hooks" / "pre-push"
    assert pp.is_file() and os.access(pp, os.X_OK)
    wrapper_text = pp.read_text()
    forbidden = re.compile(r"\$0|\$\{0|BASH_SOURCE|argv\[0\]|process\.argv|__file__|__FILE__|PROGRAM_NAME|basename")
    assert not forbidden.search(wrapper_text), f"forbidden self-name token in wrapper:\n{wrapper_text}"

    # 2) With fleet-ops pre-push stub -> installs into .git/hooks/pre-push.local.
    pp.write_text('#!/bin/bash\n# fleet-ops pre-push stub\nexec "$(dirname "$0")/pre-push.local" "$@"\n')
    pp.chmod(0o755)
    res2 = subprocess.run(["bash", "scripts/ops/install_git_hooks.sh"], cwd=repo, text=True, capture_output=True)
    assert res2.returncode == 0, res2.stderr + res2.stdout
    pp_local = repo / ".git" / "hooks" / "pre-push.local"
    assert pp_local.is_file() and os.access(pp_local, os.X_OK)
    assert not forbidden.search(pp_local.read_text())

    # 3) Docs-only commit skips pytest smoke suite via pre-push-local.sh!
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "setup scripts")
    setup_sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/master", setup_sha)

    (repo / "README.md").write_text("# Docs update\n")
    _git(repo, "commit", "-qam", "docs only")
    doc_sha = _git(repo, "rev-parse", "HEAD")

    hook_run = subprocess.run(
        ["bash", str(pp_local)],
        cwd=repo,
        env={**os.environ, "UNITARES_PYTHON": sys.executable},
        input=f"refs/heads/feat {doc_sha} refs/heads/feat {setup_sha}\n",
        text=True,
        capture_output=True,
    )
    assert hook_run.returncode == 0, hook_run.stderr + hook_run.stdout
    assert "docs-only diff — skipping pytest smoke suite" in hook_run.stdout
