"""Tests for scripts/dev/ship.sh delivery routing."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parent.parent
SHIP_SOURCE = PROJECT_ROOT / "scripts" / "dev" / "ship.sh"


def run(
    args: list[str],
    cwd: Path,
    *,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        cwd=cwd,
        env=env,
        text=True,
        capture_output=True,
        check=True,
    )


@pytest.fixture
def ship_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    script_path = repo / "scripts" / "dev" / "ship.sh"
    script_path.parent.mkdir(parents=True)
    shutil.copy2(SHIP_SOURCE, script_path)
    for name in ("_ship_branch.py", "agent_branch_prefixes.txt"):
        shutil.copy2(SHIP_SOURCE.with_name(name), script_path.with_name(name))
    script_path.chmod(script_path.stat().st_mode | stat.S_IXUSR)

    run(["git", "init", "-q", "-b", "main"], repo)
    run(["git", "config", "user.email", "t@t"], repo)
    run(["git", "config", "user.name", "t"], repo)
    run(["git", "config", "commit.gpgsign", "false"], repo)
    (repo / "README.md").write_text("seed\n")
    run(["git", "add", "README.md"], repo)
    run(["git", "commit", "-q", "-m", "seed"], repo)

    origin = tmp_path / "origin.git"
    run(["git", "init", "--bare", "-q", str(origin)], tmp_path)
    run(["git", "remote", "add", "origin", str(origin)], repo)
    run(["git", "push", "-q", "-u", "origin", "main"], repo)
    return repo


def stage_file(repo: Path, relative_path: str) -> None:
    path = repo / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{relative_path}\n")
    run(["git", "add", relative_path], repo)


def ship_plan(repo: Path, *options: str) -> dict[str, str]:
    cmd = [
        str(repo / "scripts" / "dev" / "ship.sh"),
        "--plan",
        *options,
        "test: change",
    ]
    result = run(cmd, repo)
    parsed: dict[str, str] = {}
    for line in result.stdout.splitlines():
        key, value = line.split("=", 1)
        parsed[key] = value
    return parsed


def run_direct_ship(repo: Path, *, env: dict[str, str]) -> tuple[str, str]:
    result = run(
        [
            str(repo / "scripts" / "dev" / "ship.sh"),
            "--direct",
            "test: change",
        ],
        repo,
        env=env,
    )
    message = run(["git", "log", "-1", "--format=%B"], repo).stdout
    return result.stdout, message


@pytest.mark.parametrize("executable,expected", [
    ("muse-bin-1.5.5", "muse"), ("muse", "muse"), ("codex", "codex"),
    ("claude", "claude"), ("agy", "agy"), ("opencode", "opencode"),
    ("node", None), ("unknown-client", None),
])
def test_visible_client_stops_at_first_launcher(executable, expected):
    from scripts.dev._ship_branch import visible_client

    processes = {7: (6, "bash"), 6: (5, "sh"), 5: (4, executable), 4: (1, "claude")}
    assert visible_client(7, processes) == expected
    assert visible_client(7, {}) is None
    assert visible_client(7, {7: (7, "bash")}) is None


@pytest.mark.parametrize("comm,expected", [
    ("/home/example/.grok/runtime/abc123/node/bin/node", "grok"),
    ("/usr/bin/node", None), ("/usr/bin/agent-host", None),
    ("/Applications/Cursor.app/Contents/MacOS/Cursor", "cursor"),
    ("cursor-agent", "cursor"), ("Antigravity", "antigravity"),
    ("T3 Code", "t3"), ("T3 Code (Nightly)", "t3"),
])
def test_client_executable_names(monkeypatch, comm, expected):
    from scripts.dev import _ship_branch as ship

    rows = f"7 6 /bin/zsh\n6 5 {comm}\n5 4 /bin/sh\n4 1 grok\n"
    monkeypatch.setattr(ship.subprocess, "run",
                        lambda *a, **kw: subprocess.CompletedProcess([], 0, stdout=rows))
    assert ship.visible_client(7, ship.processes()) == expected


def test_inherited_override_cannot_contradict_visible_client():
    from scripts.dev._ship_branch import branch_prefix

    with pytest.raises(ValueError, match="conflicts"):
        branch_prefix("muse", "claude")
    assert branch_prefix("muse", None) == "muse"
    assert branch_prefix("muse", "") == "muse"
    assert branch_prefix(None, "muse") == "muse"
    assert branch_prefix("agy", "gemini") == "gemini"
    assert branch_prefix("cursor", "grok") == "grok"
    assert branch_prefix("t3", "muse") == "muse"
    assert branch_prefix("t3", None) == "t3"


@pytest.mark.parametrize("shell", ["-zsh", "-bash", "-sh", "-dash", "-fish"])
def test_login_shell_keeps_inner_writer_visible(shell):
    from scripts.dev._ship_branch import branch_prefix, visible_client

    tree = {7: (6, "bash"), 6: (5, shell), 5: (4, "muse"), 4: (1, "claude")}
    writer = visible_client(7, tree)
    assert writer == "muse"
    with pytest.raises(ValueError, match="conflicts"):
        branch_prefix(writer, "claude")
    assert visible_client(7, {7: (6, "-unknown"), 6: (1, "claude")}) is None


def test_only_the_closeout_caller_is_transparent():
    from scripts.dev._ship_branch import visible_client

    tree = {7: (6, "bash"), 6: (5, "Python3.14"), 5: (4, "muse"), 4: (1, "claude")}
    assert visible_client(7, tree, "6") == "muse"
    assert visible_client(7, tree, "5") is None
    assert visible_client(7, tree) is None


def test_hidden_client_never_inherits_parent_or_defaults_to_codex(ship_repo: Path, tmp_path: Path):
    (ship_repo / "README.md").write_text("changed\n")
    # Simulate a hidden process tree, even when running inside an agent.
    ps = tmp_path / "ps"
    ps.write_text("#!/bin/sh\nexit 1\n")
    ps.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}",
           "CLAUDECODE": "1", "UNITARES_SECRETS_ENV": ""}
    env.pop("UNITARES_SHIP_AGENT", None)
    plan = run([str(ship_repo / "scripts/dev/ship.sh"), "--stage-all", "--plan", "test"],
               ship_repo, env=env)
    assert "auto_branch_prefix=(unresolved)" in plan.stdout
    assert "UNITARES_SHIP_AGENT" in plan.stderr
    for prefix in (None, "", "muse/other", "unlisted"):
        if prefix is not None:
            env["UNITARES_SHIP_AGENT"] = prefix
        result = subprocess.run([str(ship_repo / "scripts/dev/ship.sh"), "--stage-all", "test"],
                                cwd=ship_repo, env=env, capture_output=True, text=True)
        assert result.returncode == 2 and "UNITARES_SHIP_AGENT" in result.stderr
        assert run(["git", "branch", "--show-current"], ship_repo).stdout.strip() == "main"
        assert run(["git", "diff", "--cached", "--name-only"], ship_repo).stdout == ""


def test_explicit_muse_branch_in_nested_session(ship_repo: Path, tmp_path: Path):
    stage_file(ship_repo, "agents/change.py")
    ps = tmp_path / "ps"
    ps.write_text("#!/bin/sh\nexit 1\n")
    ps.chmod(0o755)
    gh = tmp_path / "gh"
    gh.write_text('#!/bin/sh\necho "https://example.invalid/pr/1"\n')
    gh.chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "CLAUDECODE": "1",
           "UNITARES_SHIP_AGENT": "muse", "UNITARES_SECRETS_ENV": "", "SHIP_NO_REVIEW": "1"}
    plan = run([str(ship_repo / "scripts/dev/ship.sh"), "--plan", "test"], ship_repo, env=env)
    assert "auto_branch_prefix=muse" in plan.stdout
    run([str(ship_repo / "scripts/dev/ship.sh"), "test: nested session"], ship_repo, env=env)
    branch = run(["git", "branch", "--show-current"], ship_repo).stdout.strip()
    assert branch.startswith("muse/auto/")
    assert run(["git", "rev-parse", "HEAD"], ship_repo).stdout == run(
        ["git", "rev-parse", f"origin/{branch}"], ship_repo).stdout


def test_stage_all_ignores_canceled_staged_runtime_edit(ship_repo: Path):
    run(["git", "checkout", "-q", "-b", "docs/topic"], ship_repo)
    stage_file(ship_repo, "agents/change.py")
    (ship_repo / "agents/change.py").unlink()
    (ship_repo / "README.md").write_text("actual change\n")
    plan = ship_plan(ship_repo, "--stage-all")
    assert plan["kind"] == "other"
    assert plan["force_auto_branch"] == "0"
    assert run(["git", "diff", "--cached", "--name-only"], ship_repo).stdout == "agents/change.py\n"


@pytest.mark.parametrize("move,expected", [(True, "runtime"), (False, "other")])
def test_stage_all_plan_matches_actual_index_for_moves_and_readds(ship_repo: Path, move, expected):
    run(["git", "checkout", "-q", "-b", "docs/topic"], ship_repo)
    stage_file(ship_repo, "agents/change.py")
    run(["git", "commit", "-qm", "track runtime path"], ship_repo)
    if move:
        (ship_repo / "agents/change.py").rename(ship_repo / "moved.txt")
    else:
        run(["git", "rm", "--cached", "agents/change.py"], ship_repo)
    (ship_repo / "README.md").write_text("only a preview\n")
    index = ship_repo / ".git/index"
    before = index.read_bytes()
    # Git can create and remove maintenance.lock asynchronously after commit.
    # Compare actual object IDs, including unreachable blobs, instead of files.
    list_objects = ["git", "cat-file", "--batch-all-objects", "--batch-check=%(objectname)"]
    objects = run(list_objects, ship_repo).stdout
    plan = ship_plan(ship_repo, "--stage-all")
    assert index.read_bytes() == before
    assert run(list_objects, ship_repo).stdout == objects
    assert plan["kind"] == expected
    assert plan["force_auto_branch"] == ("1" if move else "0")
    run(["git", "add", "-A"], ship_repo)
    assert ship_plan(ship_repo)["kind"] == expected


def test_quoted_runtime_path_still_requires_automatic_branch(ship_repo: Path):
    run(["git", "checkout", "-q", "-b", "docs/topic"], ship_repo)
    run(["git", "config", "core.quotePath", "true"], ship_repo)
    stage_file(ship_repo, "agents/café.py")
    for options in [(), ("--stage-all",)]:
        assert ship_plan(ship_repo, *options)["force_auto_branch"] == "1"


def test_auto_routes_runtime_changes_to_draft_pr_branch(ship_repo: Path) -> None:
    stage_file(ship_repo, "src/mcp_server.py")

    plan = ship_plan(ship_repo)

    assert plan["kind"] == "runtime"
    assert plan["branch"] == "main"
    assert plan["delivery"] == "draft_pr"
    assert plan["force_auto_branch"] == "1"


def test_auto_routes_detached_non_runtime_changes_to_draft_pr(ship_repo: Path) -> None:
    run(["git", "checkout", "--detach", "-q"], ship_repo)
    stage_file(ship_repo, "docs/workflow-note.md")

    plan = ship_plan(ship_repo)

    assert plan["kind"] == "other"
    assert plan["branch"] == "(detached)"
    assert plan["delivery"] == "draft_pr"
    assert plan["force_auto_branch"] == "1"


def test_auto_routes_feature_branch_docs_to_draft_pr(ship_repo: Path) -> None:
    # Draft PR for everything: non-runtime work on a named feature branch opens
    # a draft PR on that branch rather than direct-pushing
    # (docs/operations/github-workflow-conventions.md).
    run(["git", "checkout", "-q", "-b", "docs/workflow-note"], ship_repo)
    stage_file(ship_repo, "docs/workflow-note.md")

    plan = ship_plan(ship_repo)

    assert plan["kind"] == "other"
    assert plan["branch"] == "docs/workflow-note"
    assert plan["delivery"] == "draft_pr"
    assert plan["force_auto_branch"] == "0"


def test_explicit_direct_opts_out_on_feature_branch(ship_repo: Path) -> None:
    # --direct is the escape hatch from draft-PR-for-everything, for
    # docs/tests-only pushes on a named feature branch.
    run(["git", "checkout", "-q", "-b", "docs/workflow-note"], ship_repo)
    stage_file(ship_repo, "docs/workflow-note.md")

    plan = ship_plan(ship_repo, "--direct")

    assert plan["kind"] == "other"
    assert plan["branch"] == "docs/workflow-note"
    assert plan["delivery"] == "direct"
    assert plan["force_auto_branch"] == "0"


def test_explicit_draft_pr_uses_current_feature_branch(ship_repo: Path) -> None:
    run(["git", "checkout", "-q", "-b", "codex/workflow-note"], ship_repo)
    stage_file(ship_repo, "docs/workflow-note.md")

    plan = ship_plan(ship_repo, "--draft-pr")

    assert plan["kind"] == "other"
    assert plan["branch"] == "codex/workflow-note"
    assert plan["delivery"] == "draft_pr"
    assert plan["force_auto_branch"] == "0"


def test_resume_entry_does_not_source_secrets_or_touch_index(ship_repo: Path) -> None:
    shutil.copy2(PROJECT_ROOT / "scripts/dev/_ship_resume.py", ship_repo / "scripts/dev/_ship_resume.py")
    secrets = ship_repo / "must-not-source.env"
    secrets.write_text("exit 97\n")
    before = run(["git", "write-tree"], ship_repo).stdout
    result = run([str(ship_repo / "scripts/dev/ship.sh"), "--resume", "--help"], ship_repo,
                 env={**os.environ, "UNITARES_SECRETS_ENV": str(secrets)})
    assert "--reviewer" in result.stdout
    assert run(["git", "write-tree"], ship_repo).stdout == before


@pytest.mark.parametrize("review_exit", [0, 1, 2])
def test_ship_joins_review_and_surfaces_followup_after_push(ship_repo: Path, review_exit: int) -> None:
    run(["git", "checkout", "-q", "-b", "codex/review-flow"], ship_repo)
    stage_file(ship_repo, "docs/change.md")
    bin_dir = ship_repo / "fake-bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text('#!/bin/sh\necho "https://example.invalid/pr/1"\n')
    gh.chmod(0o755)
    reviewer = ship_repo / "scripts/dev/review.sh"
    reviewer.write_text('#!/bin/sh\n[ "$#" -eq 0 ] || exit 99\n'
                        '[ "$UNITARES_REVIEWER" = "claude" ] || exit 98\n'
                        f'echo "review finished: {review_exit}"\nexit {review_exit}\n')
    reviewer.chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}",
           "UNITARES_REVIEWER": "claude",
           "UNITARES_SECRETS_ENV": str(ship_repo / "no-secrets")}
    env.pop("SHIP_NO_REVIEW", None)
    result = subprocess.run([str(ship_repo / "scripts/dev/ship.sh"), "test: review flow"],
                            cwd=ship_repo, env=env, text=True, capture_output=True)
    assert result.returncode == review_exit, result.stdout + result.stderr
    assert f"review finished: {review_exit}" in result.stdout
    expected = {0: "review joined", 1: "review needs author follow-up", 2: "UNREVIEWED"}
    assert expected[review_exit] in result.stdout
    assert run(["git", "rev-parse", "HEAD"], ship_repo).stdout == run(
        ["git", "rev-parse", "origin/codex/review-flow"], ship_repo).stdout


def test_stage_all_plan_classifies_dirty_worktree_without_staging(ship_repo: Path) -> None:
    path = ship_repo / "src" / "mcp_server.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("runtime\n")

    plan = ship_plan(ship_repo, "--stage-all")

    assert plan["kind"] == "runtime"
    assert plan["delivery"] == "draft_pr"
    assert plan["force_auto_branch"] == "1"
    assert plan["stage_all"] == "1"

    status = run(["git", "status", "--porcelain=v1"], ship_repo)
    staged = run(["git", "diff", "--cached", "--name-only"], ship_repo)
    assert "?? src/" in status.stdout
    assert staged.stdout == ""


def test_direct_ship_commits_clean_message(ship_repo: Path) -> None:
    stage_file(ship_repo, "agents/foo.py")
    stdout, message = run_direct_ship(ship_repo, env={**os.environ})
    assert "Watcher-Findings:" not in message
    assert message.strip() == "test: change"
    assert "Watcher-Findings" not in stdout


def _stub_skills_sync(repo: Path, exit_code: int) -> None:
    stub = repo / "scripts" / "dev" / "sync-plugin-skills.sh"
    stub.write_text(f"#!/usr/bin/env bash\nexit {exit_code}\n")
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR)


def test_skills_ship_warns_but_continues_when_only_the_plugin_rule_drifted(
    ship_repo: Path,
) -> None:
    # sync-plugin-skills.sh --check exit 5: mirror in sync, only the plugin's
    # freshness checker drifted. A re-sync cannot fix that, so no block.
    _stub_skills_sync(ship_repo, 5)
    stage_file(ship_repo, "skills/demo/SKILL.md")

    result = subprocess.run(
        [str(ship_repo / "scripts" / "dev" / "ship.sh"), "--direct", "test: change"],
        cwd=ship_repo, text=True, capture_output=True, env=dict(os.environ),
    )

    assert result.returncode == 0, result.stderr
    assert "drifted from canonical's attestation rule" in result.stderr
    assert "test: change" in run(["git", "log", "-1", "--format=%B"], ship_repo).stdout


def test_skills_ship_blocks_when_the_plugin_mirror_is_out_of_sync(ship_repo: Path) -> None:
    _stub_skills_sync(ship_repo, 1)
    stage_file(ship_repo, "skills/demo/SKILL.md")

    result = subprocess.run(
        [str(ship_repo / "scripts" / "dev" / "ship.sh"), "--direct", "test: change"],
        cwd=ship_repo, text=True, capture_output=True, env=dict(os.environ),
    )

    assert result.returncode == 1
    assert "plugin bundle is out of sync" in result.stderr

