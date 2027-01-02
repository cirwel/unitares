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
DOC_HEALTH_PATH = ROOT / "scripts" / "diagnostics" / "check_doc_health.py"
TEST_CACHE_SH = ROOT / "scripts" / "dev" / "test-cache.sh"
PRE_PUSH_SH = ROOT / "scripts" / "git-hooks" / "pre-push-local.sh"
INSTALL_HOOKS_SH = ROOT / "scripts" / "ops" / "install_git_hooks.sh"

_spec = importlib.util.spec_from_file_location("preflight", PREFLIGHT_PATH)
pf = importlib.util.module_from_spec(_spec)
sys.modules["preflight"] = pf
_spec.loader.exec_module(pf)

_dh_spec = importlib.util.spec_from_file_location("doc_health_for_preflight", DOC_HEALTH_PATH)
dh = importlib.util.module_from_spec(_dh_spec)
sys.modules["doc_health_for_preflight"] = dh
_dh_spec.loader.exec_module(dh)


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
    _git(r, "config", "core.excludesfile", "/dev/null")
    (r / ".gitignore").write_text("__pycache__/\n*.py[cod]\n.pytest_cache/\n.coverage*\n")
    (r / "README.md").write_text("# Demo\n")
    (r / "src").mkdir()
    (r / "src" / "app.py").write_text("def real_helper():\n    return 1\n")
    _git(r, "add", ".")
    _git(r, "commit", "-q", "-m", "initial")
    base_sha = _git(r, "rev-parse", "HEAD")
    _git(r, "update-ref", "refs/remotes/origin/master", base_sha)
    return r, base_sha


def test_resolve_changed_paths_pre_push_stdin_deletions_and_dot_paths(temp_git_repo):
    repo, _ = temp_git_repo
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

    # 4) Dot-prefixed directories (.github/CONTRIBUTING.md and ./.github/CONTRIBUTING.md) keep their leading dot!
    res_dot = pf.resolve_changed_paths(
        repo,
        explicit_paths=[".github/CONTRIBUTING.md", "./.github/SECURITY.md", "./README.md"],
    )
    assert res_dot.paths == [".github/CONTRIBUTING.md", ".github/SECURITY.md", "README.md"]


@pytest.mark.parametrize("paths,expected", [
    ([], False),
    (["README.md", "AGENTS.md", ".github/CONTRIBUTING.md"], True),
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


def test_doc_health_ghost_tools_allows_first_party_symbols_only_on_dev_ops_docs(tmp_path, monkeypatch):
    monkeypatch.setattr(dh, "REPO_ROOT", tmp_path)
    _git(tmp_path, "init", "-q", "-b", "master")
    _git(tmp_path, "config", "user.email", "t@example.invalid")
    _git(tmp_path, "config", "user.name", "t")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "worker.py").write_text(
        "# see function bogus_helper() for details\n"
        "# const fake_var = 1\n"
        "async def run_internal_step():\n    pass\n"
    )
    (tmp_path / "dashboard").mkdir()
    (tmp_path / "dashboard" / "app.js").write_text("export function render_widget() {\n  return 1;\n}\n")
    (tmp_path / "elixir").mkdir()
    (tmp_path / "elixir" / "sup.ex").write_text("defmodule Sup do\n  defp restart_child_loop(), do: :ok\nend\n")
    (tmp_path / "agents" / "sdk").mkdir(parents=True)
    (tmp_path / "agents" / "sdk" / "client.py").write_text("def sdk_only_helper():\n    pass\n")

    arch = tmp_path / "docs" / "dev" / "ARCH.md"
    arch.parent.mkdir(parents=True)
    arch.write_text(
        "Calls `run_internal_step()`, `render_widget()`, `len()`, "
        "`bogus_helper()`, `fake_var()`, `untracked_scratch_fn()`, and `totally_nonexistent_tool()`.\n"
    )

    runbook = tmp_path / "docs" / "operations" / "RUNBOOK.md"
    runbook.parent.mkdir(parents=True)
    runbook.write_text("Calls `restart_child_loop()`.\n")

    guide = tmp_path / "docs" / "guides" / "GUIDE.md"
    guide.parent.mkdir(parents=True)
    guide.write_text("Calls `sdk_only_helper()`.\n")

    readme = tmp_path / "README.md"
    readme.write_text("Storefront doc calling internal `run_internal_step()`.\n")

    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-q", "-m", "seed tracked symbols")

    # Untracked scratch file in a git checkout must NOT be scanned via os.walk when git grep returns 1!
    (tmp_path / "src" / "untracked_scratch.py").write_text("def untracked_scratch_fn():\n    pass\n")
    monkeypatch.setattr(dh.os, "walk", lambda *a, **kw: pytest.fail("must not fall through to os.walk in clean git grep"))

    warnings = dh.check_ghost_tools([arch, runbook, guide, readme], {"onboard"})
    assert len(warnings) == 6
    assert any("ARCH.md:1: possible ghost tool `bogus_helper`" in w for w in warnings)
    assert any("ARCH.md:1: possible ghost tool `fake_var`" in w for w in warnings)
    assert any("ARCH.md:1: possible ghost tool `untracked_scratch_fn`" in w for w in warnings)
    assert any("ARCH.md:1: possible ghost tool `totally_nonexistent_tool`" in w for w in warnings)
    assert any("GUIDE.md:1: possible ghost tool `sdk_only_helper`" in w for w in warnings)
    assert any("README.md:1: possible ghost tool `run_internal_step`" in w for w in warnings)


def test_doc_checks_catch_contract_version_drift_dead_refs_and_standalone_pyproject(tmp_path):
    (tmp_path / "PUBLISHED_VERSION").write_text("4.1.0\n")
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "interface_contract.py").write_text('INTERFACE_CONTRACT_VERSION = "2.6.0"\n')
    (tmp_path / "docs" / "releases").mkdir(parents=True)
    (tmp_path / "docs" / "releases" / "4.1.0.md").write_text("# 4.1.0\nStatus: tagged\n")
    (tmp_path / "docs" / "INTERFACE_CONTRACT.md").write_text(
        "**Current contract:** `unitares.interface-contract.v1`, version `2.5.0`\n"
    )
    (tmp_path / "docs" / "INTERFACE_CHANGELOG.md").write_text("# History\n\n## 2.5.0 (2026-11-21)\n")
    (tmp_path / "docs" / "guides").mkdir(parents=True)
    (tmp_path / "docs" / "guides" / "BAD.md").write_text(
        "See `src/does_not_exist.py` and the latest release v3.0.0.\n"
    )
    (tmp_path / "tests").mkdir()
    shutil.copy2(ROOT / "tests" / "test_doc_contract_versions.py", tmp_path / "tests" / "test_doc_contract_versions.py")
    (tmp_path / "scripts" / "diagnostics").mkdir(parents=True)
    shutil.copy2(DOC_HEALTH_PATH, tmp_path / "scripts" / "diagnostics" / "check_doc_health.py")

    t0 = time.perf_counter()
    errors = pf.run_doc_checks(
        tmp_path,
        pf.DiffResolution(paths=["docs/INTERFACE_CONTRACT.md", "docs/guides/BAD.md"], md_added_or_renamed=False),
    )
    elapsed = time.perf_counter() - t0
    assert elapsed < 30.0
    joined = "\n".join(errors)
    assert "INTERFACE_CONTRACT_VERSION is 2.6.0" in joined
    assert "docs/INTERFACE_CHANGELOG.md:3: newest release entry is '## 2.5.0'" in joined
    assert "PUBLISHED_VERSION is 4.1.0" in joined
    assert "dead ref `src/does_not_exist.py`" in joined

    # Standalone pyproject.toml (no .md files in diff!) still triggers contested-claims lint!
    (tmp_path / "pyproject.toml").write_text(
        '[project]\ndescription = "Runtime governance for heterogeneous AI-agent fleets"\n'
    )
    rc_pyproj = pf.main(["--repo", str(tmp_path), "--paths", "pyproject.toml"])
    assert rc_pyproj == 1


def test_pre_push_preflight_fails_closed_on_non_head_unstaged_outside_diff_and_untracked(temp_git_repo, monkeypatch, capsys):
    repo, _ = temp_git_repo
    (repo / "scripts" / "diagnostics").mkdir(parents=True)
    shutil.copy2(DOC_HEALTH_PATH, repo / "scripts" / "diagnostics" / "check_doc_health.py")
    (repo / "docs").mkdir(parents=True)
    (repo / "docs" / "FLAGS.md").write_text("# Flags\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "add doc_health and FLAGS.md")
    setup_sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/master", setup_sha)

    _git(repo, "checkout", "-q", "-b", "feat/clean-doc")
    (repo / "docs" / "GUIDE.md").write_text("# Guide\n\nSee `src/app.py`.\n")
    (repo / "README.md").write_text("# Demo\n\n- [Guide](docs/GUIDE.md)\n")
    _git(repo, "add", "docs/GUIDE.md", "README.md")
    _git(repo, "commit", "-q", "-m", "clean doc commit")
    feat_sha = _git(repo, "rev-parse", "HEAD")
    stdin_line = f"refs/heads/feat/clean-doc {feat_sha} refs/heads/feat/clean-doc {setup_sha}\n"

    # (a) Pushing a non-HEAD commit/branch fails closed (exit 1).
    _git(repo, "checkout", "-q", "master")
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(read=lambda: stdin_line))
    assert pf.main(["--repo", str(repo), "--stdin-pre-push"]) == 1
    err_non_head = capsys.readouterr().err
    assert "Pre-push refused: pushed ref refs/heads/feat/clean-doc" in err_non_head
    assert "differs from checked-out HEAD" in err_non_head

    # Switch back to feat/clean-doc so local_sha == HEAD.
    _git(repo, "checkout", "-q", "feat/clean-doc")

    # (b) Unstaged edit on a file OUTSIDE sub_diff.paths (docs/FLAGS.md) fails closed (exit 1).
    (repo / "docs" / "FLAGS.md").write_text("# Dirty unstaged edit\n")
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(read=lambda: stdin_line))
    assert pf.main(["--repo", str(repo), "--stdin-pre-push"]) == 1
    err_unstaged = capsys.readouterr().err
    assert "Pre-push refused: working tree has uncommitted or untracked changes" in err_unstaged
    assert "docs/FLAGS.md" in err_unstaged
    _git(repo, "checkout", "-q", "--", "docs/FLAGS.md")

    # (c) Untracked non-ignored file (src/untracked_helper.py) fails closed (exit 1).
    untracked = repo / "src" / "untracked_helper.py"
    untracked.write_text("x = 1\n")
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(read=lambda: stdin_line))
    assert pf.main(["--repo", str(repo), "--stdin-pre-push"]) == 1
    err_untracked = capsys.readouterr().err
    assert "Pre-push refused: working tree has uncommitted or untracked changes" in err_untracked
    assert "src/untracked_helper.py" in err_untracked
    untracked.unlink()

    # (d) Clean working tree with local_sha == HEAD passes cleanly (exit 0)!
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(read=lambda: stdin_line))
    assert pf.main(["--repo", str(repo), "--stdin-pre-push"]) == 0
    capsys.readouterr()

    # (e) Remote branch deletion ((delete) 0000...) passes cleanly (exit 0).
    zero = "0" * 40
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(read=lambda: f"(delete) {zero} refs/heads/old {feat_sha}\n"))
    assert pf.main(["--repo", str(repo), "--stdin-pre-push"]) == 0

    # (f) Invalid/nonexistent --base ref fails closed (exit 1) instead of silently passing as 0 paths!
    assert pf.main(["--repo", str(repo), "--base", "refs/heads/nonexistent"]) == 1
    assert "base ref 'refs/heads/nonexistent' does not resolve" in capsys.readouterr().err

    # (g) Unpeelable <lsha> on pre-push fails closed (exit 1).
    monkeypatch.setattr(sys, "stdin", SimpleNamespace(read=lambda: f"refs/heads/feat/clean-doc {'deadbeef' * 5} refs/heads/feat/clean-doc {setup_sha}\n"))
    assert pf.main(["--repo", str(repo), "--stdin-pre-push"]) == 1
    assert "does not resolve to a valid commit" in capsys.readouterr().err


def test_tool_surface_check_reports_headroom_contract_recovery_and_zero_arg_edge_main(tmp_path, monkeypatch, capsys):
    import scripts.diagnostics.tool_surface_cost as cost
    import src.interface_contract as ic
    import scripts.diagnostics.generate_tool_docs as gen_docs
    import scripts.dev.tool_edge_index as edge_idx

    monkeypatch.setenv("UNITARES_TOOL_ADVERTISEMENT", "full")
    monkeypatch.setattr(pf, "PROGRESSIVE_FLOOR_BYTES", 40_200)
    monkeypatch.setattr(pf, "PROGRESSIVE_CEILING_BYTES", 42_200)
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

    # Match tool_edge_index.main's real 0-arg signature!
    edge_argv_seen: list[list[str]] = []

    def zero_arg_edge_main() -> int:
        edge_argv_seen.append(list(sys.argv[1:]))
        return 0

    monkeypatch.setattr(edge_idx, "main", zero_arg_edge_main)

    errors = pf.check_tool_surface_in_process(tmp_path)
    out = capsys.readouterr().out
    assert "progressive surface: 42,100 / 42,200 B (100 B headroom)" in out
    assert edge_argv_seen == [["--check"]]
    assert len(errors) == 1
    assert "sync_state (input_schema_sha256: 111111111111 -> bbbbbbbbbbbb)" in errors[0]
    assert 'python3 scripts/dev/prepare_interface_release.py --version 2.6.1 --summary "..."' in errors[0]
    assert os.environ.get("UNITARES_TOOL_ADVERTISEMENT") == "full"


def test_real_tool_surface_in_process_invokes_actual_generators_cleanly():
    """End-to-end check against real generate_tool_docs.main and 0-arg tool_edge_index.main."""
    errors = pf.check_tool_surface_in_process(ROOT)
    assert errors == [], f"real repo tool-surface preflight failed: {errors}"


def test_real_repo_docs_preflight_skips_heavy_checks(monkeypatch):
    monkeypatch.setattr(pf, "check_tool_surface_in_process", lambda *a: pytest.fail("docs diff called tool surface check"))
    t0 = time.perf_counter()
    assert pf.main(["--repo", str(ROOT), "--paths", "README.md"]) == 0
    assert time.perf_counter() - t0 < 30.0


def test_test_cache_has_pass_detects_coverage_and_quick_entries(temp_git_repo):
    repo, _ = temp_git_repo
    (repo / "scripts" / "dev").mkdir(parents=True)
    shutil.copy2(TEST_CACHE_SH, repo / "scripts" / "dev" / "test-cache.sh")

    env = {**os.environ, "UNITARES_PYTHON": sys.executable}
    miss = subprocess.run(
        ["bash", "scripts/dev/test-cache.sh", "--has-pass"],
        cwd=repo,
        env=env,
        text=True,
        capture_output=True,
    )
    assert miss.returncode == 1

    runner = repo / "scripts" / "dev" / "test_cache_runner.py"
    runner.write_text(
        "import argparse, pathlib, shutil\n"
        "p = argparse.ArgumentParser()\n"
        "p.add_argument('--output'); p.add_argument('--cache-file')\n"
        "p.add_argument('--cache-format'); p.add_argument('--cache-label')\n"
        "p.add_argument('--lock-dir'); p.add_argument('cmd', nargs='*')\n"
        "a, _ = p.parse_known_args()\n"
        "cf = pathlib.Path(a.cache_file); cf.parent.mkdir(parents=True, exist_ok=True)\n"
        "cf.write_text(a.cache_format + '\\n1 passed in 0.01s\\n')\n"
        "shutil.rmtree(a.lock_dir, ignore_errors=True)\n"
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


def test_install_git_hooks_and_pre_push_fast_exits_and_dirty_tree_guard(temp_git_repo, tmp_path):
    repo, _ = temp_git_repo
    (repo / "scripts" / "git-hooks").mkdir(parents=True)
    (repo / "scripts" / "ops").mkdir(parents=True)
    (repo / "scripts" / "dev").mkdir(parents=True)
    (repo / "docs").mkdir(parents=True)
    (repo / "docs" / "FLAGS.md").write_text("# Flags\n")
    (repo / "tests").mkdir(parents=True)
    (repo / "tests" / "smoke_test.py").write_text(
        "import pytest\n@pytest.mark.smoke\ndef test_ok():\n    assert True\n"
    )
    # The smoke run in step 4(d) writes tests/__pycache__/. The real repository
    # ignores bytecode, so the fixture does too; otherwise every later clean-tree
    # case is refused for a file the hook itself caused to exist.
    (repo / ".gitignore").write_text("__pycache__/\n*.py[cod]\n")
    (repo / "scripts" / "git-hooks" / "pre-commit-combined").write_text("#!/bin/bash\nexit 0\n")
    shutil.copy2(PRE_PUSH_SH, repo / "scripts" / "git-hooks" / "pre-push-local.sh")
    shutil.copy2(INSTALL_HOOKS_SH, repo / "scripts" / "ops" / "install_git_hooks.sh")
    shutil.copy2(PREFLIGHT_PATH, repo / "scripts" / "dev" / "preflight.py")
    shutil.copy2(TEST_CACHE_SH, repo / "scripts" / "dev" / "test-cache.sh")

    # External core.hooksPath must fail clearly (exit 1) without touching global_hooks,
    # because git ignores .git/hooks when core.hooksPath points elsewhere!
    global_hooks = tmp_path / "global-hooks"
    global_hooks.mkdir()
    _git(repo, "config", "core.hooksPath", str(global_hooks))
    bad_hooks_path = subprocess.run(["bash", "scripts/ops/install_git_hooks.sh"], cwd=repo, text=True, capture_output=True)
    assert bad_hooks_path.returncode == 1
    assert "core.hooksPath" in bad_hooks_path.stderr
    assert list(global_hooks.iterdir()) == [], "must not write into external core.hooksPath"
    _git(repo, "config", "--unset", "core.hooksPath")

    # 1) Without fleet-ops stub -> installs into .git/hooks/pre-push with zero self-name tokens.
    res1 = subprocess.run(["bash", "scripts/ops/install_git_hooks.sh"], cwd=repo, text=True, capture_output=True)
    assert res1.returncode == 0, res1.stderr + res1.stdout
    pp = repo / ".git" / "hooks" / "pre-push"
    assert pp.is_file() and os.access(pp, os.X_OK)
    wrapper_text = pp.read_text()
    forbidden = re.compile(r"\$0|\$\{0|BASH_SOURCE|argv\[0\]|process\.argv|__file__|__FILE__|PROGRAM_NAME|basename")
    assert not forbidden.search(wrapper_text), f"forbidden self-name token in wrapper:\n{wrapper_text}"

    # 1b) Foreign hook in non-TTY shell refuses to overwrite without --force, and succeeds with --force!
    pp.write_text("#!/bin/bash\n# custom foreign pre-push\nexit 0\n")
    refused = subprocess.run(["bash", "scripts/ops/install_git_hooks.sh"], cwd=repo, text=True, capture_output=True)
    assert refused.returncode == 1
    assert "Non-interactive shell: refusing to overwrite existing hook (pass --force to replace)" in refused.stdout
    assert "custom foreign pre-push" in pp.read_text()

    forced = subprocess.run(["bash", "scripts/ops/install_git_hooks.sh", "--force"], cwd=repo, text=True, capture_output=True)
    assert forced.returncode == 0, forced.stderr + forced.stdout
    assert "scripts/git-hooks/pre-push-local.sh" in pp.read_text()
    # Remove backup files created inside .git/hooks during force test
    for bkp in (repo / ".git" / "hooks").glob("*.backup.*"):
        bkp.unlink()

    # 2) With any outer pre-push dispatcher chaining into pre-push.local -> installs into .git/hooks/pre-push.local.
    pp.write_text('#!/bin/bash\nexec "$(dirname "$0")/pre-push.local" "$@"\n')
    pp.chmod(0o755)
    res2 = subprocess.run(["bash", "scripts/ops/install_git_hooks.sh"], cwd=repo, text=True, capture_output=True)
    assert res2.returncode == 0, res2.stderr + res2.stdout
    pp_local = repo / ".git" / "hooks" / "pre-push.local"
    assert pp_local.is_file() and os.access(pp_local, os.X_OK)
    assert not forbidden.search(pp_local.read_text())

    # 3) Docs-only commit on clean HEAD skips pytest smoke suite via pre-push-local.sh!
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "setup scripts")
    setup_sha = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/master", setup_sha)

    (repo / "README.md").write_text("# Docs update\n")
    _git(repo, "commit", "-qam", "docs only")
    doc_sha = _git(repo, "rev-parse", "HEAD")

    env = {**os.environ, "UNITARES_PYTHON": sys.executable}
    hook_run = subprocess.run(
        ["bash", str(pp_local)],
        cwd=repo,
        env=env,
        input=f"refs/heads/feat {doc_sha} refs/heads/feat {setup_sha}\n",
        text=True,
        capture_output=True,
    )
    assert hook_run.returncode == 0, hook_run.stderr + hook_run.stdout
    assert "docs-only diff — skipping pytest smoke suite" in hook_run.stdout

    # 4) pre-push-local.sh fails closed (exit 1) on:
    #    (a) non-HEAD push, (b) unstaged edit outside diff (docs/FLAGS.md), (c) untracked file (src/untracked_helper.py),
    #    and passes (exit 0) when local_sha == HEAD and working tree is clean!
    (repo / "src" / "app.py").write_text("def real_helper():\n    return 2\n")
    _git(repo, "commit", "-qam", "code change")
    code_sha = _git(repo, "rev-parse", "HEAD")
    code_stdin = f"refs/heads/feat {code_sha} refs/heads/feat {doc_sha}\n"

    # (a) Non-HEAD push (pushing doc_sha while checked out at code_sha)
    non_head_run = subprocess.run(
        ["bash", str(pp_local)],
        cwd=repo,
        env=env,
        input=f"refs/heads/feat {doc_sha} refs/heads/feat {setup_sha}\n",
        text=True,
        capture_output=True,
    )
    assert non_head_run.returncode == 1
    assert "Pre-push refused: pushed ref refs/heads/feat" in non_head_run.stderr
    assert "differs from checked-out HEAD" in non_head_run.stderr

    # (a2) A recovery snapshot of a non-HEAD commit has no delivery to validate, even
    #      while the tree is dirty. The exemption is the exact namespace on the REMOTE
    #      ref, and a branch pushed beside a snapshot is still refused.
    snapshot = f"{doc_sha} {doc_sha} refs/wip-backup/v2/worktrees/{setup_sha} {'0' * 40}\n"
    branch = f"refs/heads/feat {doc_sha} refs/heads/feat {setup_sha}\n"
    (repo / "docs" / "FLAGS.md").write_text("# Unfinished edit\n")
    for stdin, expected in [
        (snapshot, 0),
        (snapshot.replace("/worktrees/", "/branches/"), 0),
        (snapshot + branch, 1),
        (branch + snapshot, 1),
        (snapshot.replace("refs/wip-backup/v2/worktrees/", "refs/heads/"), 1),
        (snapshot.replace("/worktrees/", "/other/"), 1),
        (f"refs/wip-backup/v2/worktrees/{setup_sha} {doc_sha} refs/heads/feat {setup_sha}\n", 1),
    ]:
        run = subprocess.run(
            ["bash", str(pp_local)], cwd=repo, env=env, input=stdin, text=True, capture_output=True
        )
        assert run.returncode == expected, (stdin, run.stderr + run.stdout)
    _git(repo, "checkout", "-q", "--", "docs/FLAGS.md")

    # (b) Unstaged edit on docs/FLAGS.md (outside diff doc_sha..code_sha)
    (repo / "docs" / "FLAGS.md").write_text("# Unstaged edit\n")
    unstaged_run = subprocess.run(
        ["bash", str(pp_local)],
        cwd=repo,
        env=env,
        input=code_stdin,
        text=True,
        capture_output=True,
    )
    assert unstaged_run.returncode == 1
    assert "Pre-push refused: working tree has uncommitted or untracked changes" in unstaged_run.stderr
    assert "docs/FLAGS.md" in unstaged_run.stderr
    _git(repo, "checkout", "-q", "--", "docs/FLAGS.md")

    # (c) Untracked non-ignored file (src/untracked_helper.py)
    untracked = repo / "src" / "untracked_helper.py"
    untracked.write_text("x = 1\n")
    untracked_run = subprocess.run(
        ["bash", str(pp_local)],
        cwd=repo,
        env=env,
        input=code_stdin,
        text=True,
        capture_output=True,
    )
    assert untracked_run.returncode == 1
    assert "Pre-push refused: working tree has uncommitted or untracked changes" in untracked_run.stderr
    assert "src/untracked_helper.py" in untracked_run.stderr
    untracked.unlink()

    # (d) Clean working tree at HEAD runs smoke tests and passes cleanly (exit 0)!
    clean_run = subprocess.run(
        ["bash", str(pp_local)],
        cwd=repo,
        env=env,
        input=code_stdin,
        text=True,
        capture_output=True,
    )
    assert clean_run.returncode == 0, clean_run.stderr + clean_run.stdout
    assert "Running smoke tests" in clean_run.stdout

    # (e) A snapshot beside a valid branch is left out of what preflight sees, and the
    #     branch is still checked: the push reaches the smoke tests.
    for stdin in (snapshot + code_stdin, code_stdin + snapshot):
        mixed_run = subprocess.run(
            ["bash", str(pp_local)], cwd=repo, env=env, input=stdin, text=True, capture_output=True
        )
        assert mixed_run.returncode == 0, mixed_run.stderr + mixed_run.stdout
        assert "Running smoke tests" in mixed_run.stdout

    # 5) Annotated tags (whose <lsha> is a tag object, not a commit object):
    #    (a) annotated tag on HEAD passes both preflight.py --stdin-pre-push and pre-push-local.sh!
    #    (b) annotated tag on an ancestor commit of origin/master (while HEAD is ahead at code_sha)
    #        passes both preflight.py --stdin-pre-push and pre-push-local.sh and skips with 0 changed paths!
    #    (c) annotated tag on an unmerged non-HEAD commit fails closed (exit 1)!
    zero = "0" * 40
    _git(repo, "tag", "-a", "v0.0.2", "-m", "release on HEAD", code_sha)
    tag_head_obj = _git(repo, "rev-parse", "v0.0.2")
    assert tag_head_obj != code_sha  # real tag object SHA!
    tag_head_stdin = f"refs/tags/v0.0.2 {tag_head_obj} refs/tags/v0.0.2 {zero}\n"

    pf_tag_head = subprocess.run(
        [sys.executable, "scripts/dev/preflight.py", "--repo", str(repo), "--stdin-pre-push"],
        cwd=repo,
        input=tag_head_stdin,
        text=True,
        capture_output=True,
    )
    assert pf_tag_head.returncode == 0, pf_tag_head.stderr + pf_tag_head.stdout

    sh_tag_head = subprocess.run(
        ["bash", str(pp_local)],
        cwd=repo,
        env=env,
        input=tag_head_stdin,
        text=True,
        capture_output=True,
    )
    assert sh_tag_head.returncode == 0, sh_tag_head.stderr + sh_tag_head.stdout

    # Tag on ancestor of origin/master (setup_sha) while checked-out HEAD is ahead at code_sha:
    _git(repo, "tag", "-a", "v0.0.1", "-m", "release on merged master", setup_sha)
    tag_anc_obj = _git(repo, "rev-parse", "v0.0.1")
    assert tag_anc_obj != setup_sha
    tag_anc_stdin = f"refs/tags/v0.0.1 {tag_anc_obj} refs/tags/v0.0.1 {zero}\n"

    pf_tag_anc = subprocess.run(
        [sys.executable, "scripts/dev/preflight.py", "--repo", str(repo), "--stdin-pre-push"],
        cwd=repo,
        input=tag_anc_stdin,
        text=True,
        capture_output=True,
    )
    assert pf_tag_anc.returncode == 0, pf_tag_anc.stderr + pf_tag_anc.stdout
    assert "no changed paths to check" in pf_tag_anc.stdout

    sh_tag_anc = subprocess.run(
        ["bash", str(pp_local)],
        cwd=repo,
        env=env,
        input=tag_anc_stdin,
        text=True,
        capture_output=True,
    )
    assert sh_tag_anc.returncode == 0, sh_tag_anc.stderr + sh_tag_anc.stdout
    assert "0 changed paths" in sh_tag_anc.stdout
    assert "Running smoke tests" not in sh_tag_anc.stdout

    # Tag on unmerged non-HEAD commit (doc_sha != HEAD code_sha, and doc_sha is not in origin/master):
    _git(repo, "tag", "-a", "v0.0.9", "-m", "unmerged non-head tag", doc_sha)
    tag_unmerged_obj = _git(repo, "rev-parse", "v0.0.9")
    tag_unmerged_stdin = f"refs/tags/v0.0.9 {tag_unmerged_obj} refs/tags/v0.0.9 {zero}\n"

    pf_tag_bad = subprocess.run(
        [sys.executable, "scripts/dev/preflight.py", "--repo", str(repo), "--stdin-pre-push"],
        cwd=repo,
        input=tag_unmerged_stdin,
        text=True,
        capture_output=True,
    )
    assert pf_tag_bad.returncode == 1
    assert "not an ancestor of origin/master" in pf_tag_bad.stderr

    sh_tag_bad = subprocess.run(
        ["bash", str(pp_local)],
        cwd=repo,
        env=env,
        input=tag_unmerged_stdin,
        text=True,
        capture_output=True,
    )
    assert sh_tag_bad.returncode == 1
    assert "not an ancestor of origin/master" in sh_tag_bad.stderr

    # 6) Older-worktree fallback: when scripts/git-hooks/pre-push-local.sh is absent on the checked-out
    #    branch, the installed pre-push wrapper prints a notice and runs fallback pytest -m smoke!
    (repo / "scripts" / "git-hooks" / "pre-push-local.sh").unlink()
    fallback_run = subprocess.run(
        ["bash", str(pp_local)],
        cwd=repo,
        env=env,
        input=code_stdin,
        text=True,
        capture_output=True,
    )
    assert fallback_run.returncode == 0, fallback_run.stderr + fallback_run.stdout
    assert "pre-push-local.sh absent on this branch; running fallback pytest -m smoke" in fallback_run.stderr
    assert "1 passed" in fallback_run.stdout


def test_preflight_catches_merged_skill_freshness_staleness(temp_git_repo, capsys):
    repo, _ = temp_git_repo
    (repo / "scripts" / "client").mkdir(parents=True)
    shutil.copy2(ROOT / "scripts" / "client" / "_check_freshness.py", repo / "scripts" / "client" / "_check_freshness.py")
    shutil.copy2(ROOT / "src" / "skill_attestations.py", repo / "src" / "skill_attestations.py")
    (repo / "src" / "__init__.py").write_text("")
    skill_dir = repo / "skills" / "demo"
    skill_dir.mkdir(parents=True)
    today = time.strftime("%Y-%m-%d", time.gmtime())
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: demo\n"
        f'last_verified: "{today}"\n'
        "freshness_days: 14\n"
        "source_files:\n"
        "  - unitares/src/app.py\n"
        "---\n\n# Demo v1\n"
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "seed checker and skill")

    stamp_env = {**os.environ, "SKILL_ATTESTATION_VERIFIER": "test-verifier"}
    checker = repo / "scripts" / "client" / "_check_freshness.py"
    subprocess.run(
        [sys.executable, str(checker), str(repo), str(repo.parent), "--stamp", "demo"],
        env=stamp_env, check=True, capture_output=True, text=True,
    )
    _git(repo, "add", "skills/.attestations")
    _git(repo, "commit", "-q", "-m", "stamp demo v1")
    master_base = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/master", master_base)

    # Feature branch modifies src/app.py and stamps demo v1: locally FRESH on HEAD.
    _git(repo, "checkout", "-q", "-b", "feat/app-change")
    (repo / "src" / "app.py").write_text("def real_helper():\n    return 2\n")
    subprocess.run(
        [sys.executable, str(checker), str(repo), str(repo.parent), "--stamp", "demo"],
        env=stamp_env, check=True, capture_output=True, text=True,
    )
    _git(repo, "add", "src/app.py", "skills/.attestations")
    _git(repo, "commit", "-q", "-m", "feat change + stamp")

    # Meanwhile master updates skills/demo/SKILL.md and stamps it: simulated merge is STALE!
    _git(repo, "checkout", "-q", "master")
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: demo\n"
        f'last_verified: "{today}"\n'
        "freshness_days: 14\n"
        "source_files:\n"
        "  - unitares/src/app.py\n"
        "---\n\n# Demo v2\n"
    )
    subprocess.run(
        [sys.executable, str(checker), str(repo), str(repo.parent), "--stamp", "demo"],
        env=stamp_env, check=True, capture_output=True, text=True,
    )
    _git(repo, "add", "skills")
    _git(repo, "commit", "-q", "-m", "master updates SKILL.md")
    master_new = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/master", master_new)

    _git(repo, "checkout", "-q", "feat/app-change")
    assert pf.main(["--repo", str(repo)]) == 1
    assert "[skill-freshness]" in capsys.readouterr().err
    assert pf.main(["--repo", str(repo), "--base", master_base]) == 1
    assert "[skill-freshness]" in capsys.readouterr().err

    # Merging master and re-stamping clears preflight cleanly.
    _git(repo, "merge", "--no-edit", "origin/master")
    subprocess.run(
        [sys.executable, str(checker), str(repo), str(repo.parent), "--stamp", "demo"],
        env=stamp_env, check=True, capture_output=True, text=True,
    )
    _git(repo, "add", "skills/.attestations")
    _git(repo, "commit", "-q", "-m", "re-stamp merged SKILL.md")
    assert pf.main(["--repo", str(repo)]) == 0
    capsys.readouterr()

    # Master-only new citation: branch modifies src/extra.py while master adds a
    # skill citing unitares/src/extra.py (never cited on HEAD).
    _git(repo, "checkout", "-q", "master")
    (repo / "src" / "extra.py").write_text("VALUE = 1\n")
    _git(repo, "add", "src/extra.py")
    _git(repo, "commit", "-q", "-m", "seed src/extra.py on master")
    _git(repo, "update-ref", "refs/remotes/origin/master", _git(repo, "rev-parse", "HEAD"))

    _git(repo, "checkout", "-q", "-b", "feat/extra-file")
    (repo / "src" / "extra.py").write_text("VALUE = 2\n")
    _git(repo, "commit", "-qam", "modify src/extra.py on feature branch")

    _git(repo, "checkout", "-q", "master")
    extra_skill = repo / "skills" / "extra"
    extra_skill.mkdir(parents=True)
    (extra_skill / "SKILL.md").write_text(
        "---\n"
        "name: extra\n"
        f'last_verified: "{today}"\n'
        "freshness_days: 14\n"
        "source_files:\n"
        "  - unitares/src/extra.py\n"
        "---\n\n# Extra\n"
    )
    _git(repo, "add", "skills/extra/SKILL.md")
    subprocess.run(
        [sys.executable, str(checker), str(repo), str(repo.parent), "--stamp", "extra"],
        env=stamp_env, check=True, capture_output=True, text=True,
    )
    _git(repo, "add", "skills")
    _git(repo, "commit", "-q", "-m", "master adds extra skill citing src/extra.py")
    _git(repo, "update-ref", "refs/remotes/origin/master", _git(repo, "rev-parse", "HEAD"))

    _git(repo, "checkout", "-q", "feat/extra-file")
    assert pf.main(["--repo", str(repo)]) == 1
    assert "[skill-freshness]" in capsys.readouterr().err


def test_preflight_skill_freshness_respects_unitares_projects_root(temp_git_repo, tmp_path, monkeypatch, capsys):
    repo, _ = temp_git_repo
    (repo / "scripts" / "client").mkdir(parents=True)
    shutil.copy2(ROOT / "scripts" / "client" / "_check_freshness.py", repo / "scripts" / "client" / "_check_freshness.py")
    shutil.copy2(ROOT / "src" / "skill_attestations.py", repo / "src" / "skill_attestations.py")
    (repo / "src" / "__init__.py").write_text("")

    ext_root = tmp_path / "external_projects"
    (ext_root / "peer_repo").mkdir(parents=True)
    (ext_root / "peer_repo" / "spec.md").write_text("# Peer v1\n")

    today = time.strftime("%Y-%m-%d", time.gmtime())
    skill_dir = repo / "skills" / "cross"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: cross\n"
        f'last_verified: "{today}"\n'
        "freshness_days: 14\n"
        "source_files:\n"
        "  - peer_repo/spec.md\n"
        "---\n\n# Cross\n"
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "seed cross-repo skill")
    stamp_env = {**os.environ, "SKILL_ATTESTATION_VERIFIER": "test-verifier"}
    checker = repo / "scripts" / "client" / "_check_freshness.py"
    subprocess.run(
        [sys.executable, str(checker), str(repo), str(ext_root), "--stamp", "cross"],
        env=stamp_env, check=True, capture_output=True, text=True,
    )
    _git(repo, "add", "skills/.attestations")
    _git(repo, "commit", "-q", "-m", "stamp cross-repo skill")
    _git(repo, "update-ref", "refs/remotes/origin/master", _git(repo, "rev-parse", "HEAD"))

    # Modify the skill and external peer file without re-stamping: with UNITARES_PROJECTS_ROOT
    # pointing at external_projects, preflight detects the cross-repo staleness.
    _git(repo, "checkout", "-q", "-b", "feat/cross")
    (ext_root / "peer_repo" / "spec.md").write_text("# Peer v2\n")
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: cross\n"
        f'last_verified: "{today}"\n'
        "freshness_days: 14\n"
        "source_files:\n"
        "  - peer_repo/spec.md\n"
        "---\n\n# Cross v2\n"
    )
    _git(repo, "commit", "-qam", "edit cross skill")

    monkeypatch.setenv("UNITARES_PROJECTS_ROOT", str(ext_root))
    assert pf.main(["--repo", str(repo)]) == 1
    assert "[skill-freshness]" in capsys.readouterr().err


def test_preflight_catches_deleted_vouching_base_attestation(temp_git_repo, capsys):
    repo, _ = temp_git_repo
    (repo / "scripts" / "client").mkdir(parents=True)
    shutil.copy2(ROOT / "scripts" / "client" / "_check_freshness.py", repo / "scripts" / "client" / "_check_freshness.py")
    shutil.copy2(ROOT / "src" / "skill_attestations.py", repo / "src" / "skill_attestations.py")
    (repo / "src" / "__init__.py").write_text("")
    skill_dir = repo / "skills" / "demo"
    skill_dir.mkdir(parents=True)
    today = time.strftime("%Y-%m-%d", time.gmtime())
    (skill_dir / "SKILL.md").write_text(
        "---\n"
        "name: demo\n"
        f'last_verified: "{today}"\n'
        "freshness_days: 14\n"
        "source_files:\n"
        "  - unitares/src/app.py\n"
        "---\n\n# Demo v1\n"
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "seed demo skill")

    stamp_env = {**os.environ, "SKILL_ATTESTATION_VERIFIER": "test-verifier"}
    checker = repo / "scripts" / "client" / "_check_freshness.py"
    subprocess.run(
        [sys.executable, str(checker), str(repo), str(repo.parent), "--stamp", "demo"],
        env=stamp_env, check=True, capture_output=True, text=True,
    )
    _git(repo, "add", "skills/.attestations")
    _git(repo, "commit", "-q", "-m", "stamp demo v1")
    _git(repo, "update-ref", "refs/remotes/origin/master", _git(repo, "rev-parse", "HEAD"))

    adir = repo / "skills" / ".attestations" / "demo"
    [base_att] = sorted(adir.glob("*.json"))

    _git(repo, "checkout", "-q", "-b", "feat/replace-attestation")
    (repo / "src" / "app.py").write_text("def real_helper():\n    return 2\n")
    base_att.unlink()
    subprocess.run(
        [sys.executable, str(checker), str(repo), str(repo.parent), "--stamp", "demo"],
        env=stamp_env, check=True, capture_output=True, text=True,
    )
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "replace base attestation")

    assert pf.main(["--repo", str(repo)]) == 1
    err = capsys.readouterr().err
    assert "[skill-freshness]" in err
    assert base_att.name in err
