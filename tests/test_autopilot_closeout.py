"""Tests for scripts/dev/autopilot_closeout.py."""

from __future__ import annotations

import importlib.util
import os
import sys
from pathlib import Path

import pytest


@pytest.fixture(scope="module")
def autopilot_module():
    project_root = Path(__file__).resolve().parent.parent
    module_path = project_root / "scripts" / "dev" / "autopilot_closeout.py"
    spec = importlib.util.spec_from_file_location("autopilot_closeout", module_path)
    assert spec and spec.loader, f"could not load {module_path}"
    module = importlib.util.module_from_spec(spec)
    sys.modules["autopilot_closeout"] = module
    spec.loader.exec_module(module)
    return module


def _git_state(module, *, entries: list[str], delivery: str = "local_changes"):
    return module.closeout_lib.GitState(
        branch="codex/test",
        dirty=bool(entries),
        entries=entries,
        staged=[],
        unstaged=[module.porcelain_path(entry) for entry in entries],
        untracked=[],
        head="abc123",
        upstream="origin/codex/test",
        ahead=0,
        behind=0,
        delivery_status=delivery,
        delivery_detail="test detail",
    )


def _closeout(module, state):
    return module.closeout_lib.CloseoutResult(
        workspace="/repo",
        git=state,
        baseline_path=None,
        baseline_used=False,
        stashed=False,
        stash_message=None,
        repo_processes=[],
        expected_repo_processes=[],
        stopped_processes=[],
        booted_out_labels=[],
        errors=[],
        branch_hygiene=None,
    )


def _probe(module, name: str, status: str = "ok", detail: str = "ok"):
    return module.CommandProbe(
        name=name,
        status=status,
        detail=detail,
        command=[],
    )


def test_ship_calls_identify_the_wrapper_to_its_child_only(autopilot_module, tmp_path, monkeypatch):
    monkeypatch.delenv("_UNITARES_SHIP_WRAPPER_PID", raising=False)
    script = tmp_path / "scripts/dev/ship.sh"
    script.parent.mkdir(parents=True)
    script.write_text('#!/bin/sh\necho "$_UNITARES_SHIP_WRAPPER_PID"\n')
    script.chmod(0o755)
    for invoke in (autopilot_module.run_ship_plan, autopilot_module.run_ship):
        probe = invoke(tmp_path, "test", stage_all=False)
        assert probe.stdout.strip() == str(os.getpid())
    assert "_UNITARES_SHIP_WRAPPER_PID" not in os.environ


def test_auto_test_policy_skips_docs_only_changes(autopilot_module):
    state = _git_state(
        autopilot_module,
        entries=[" M docs/operations/runbook.md", " M commands/closeout.md"],
    )

    command = autopilot_module.test_command_for_policy("auto", state)

    assert command is None


def test_auto_test_policy_runs_for_code_changes(autopilot_module):
    state = _git_state(
        autopilot_module,
        entries=[" M scripts/dev/autopilot_closeout.py"],
    )

    command = autopilot_module.test_command_for_policy("auto", state)

    assert command == ["./scripts/dev/test-cache.sh"]


def test_policy_marks_local_changes_as_human_required(autopilot_module):
    state = _git_state(autopilot_module, entries=[" M src/foo.py"])
    result = autopilot_module.policy_from_result(
        closeout=_closeout(autopilot_module, state),
        tests=_probe(autopilot_module, "test-cache", status="skipped"),
        ship_plan=_probe(autopilot_module, "ship-plan", status="skipped"),
        ship=_probe(autopilot_module, "ship", status="skipped"),
        ship_requested=False,
    )

    assert result.policy == "needs_human"
    assert "local changes are not committed" in result.human_required[0]


def test_policy_marks_failed_test_as_blocked(autopilot_module):
    state = _git_state(autopilot_module, entries=[], delivery="pushed_branch")
    result = autopilot_module.policy_from_result(
        closeout=_closeout(autopilot_module, state),
        tests=_probe(
            autopilot_module,
            "test-cache",
            status="failed",
            detail="exit 1",
        ),
        ship_plan=_probe(autopilot_module, "ship-plan", status="skipped"),
        ship=_probe(autopilot_module, "ship", status="skipped"),
        ship_requested=False,
    )

    assert result.policy == "blocked"
    assert result.blockers == ["test-cache failed: exit 1"]


def test_ship_preflight_blocks_on_failed_tests(autopilot_module):
    state = _git_state(autopilot_module, entries=[" M src/foo.py"])

    blockers = autopilot_module.ship_preflight_blockers(
        tests=_probe(autopilot_module, "test-cache", status="failed", detail="exit 1"),
        closeout=_closeout(autopilot_module, state),
    )

    assert blockers == ["tests failed (exit 1)"]


def test_render_text_includes_policy_and_delivery(autopilot_module):
    state = _git_state(autopilot_module, entries=[" M src/foo.py"])
    closeout = _closeout(autopilot_module, state)
    policy = autopilot_module.policy_from_result(
        closeout=closeout,
        tests=_probe(autopilot_module, "test-cache", status="skipped"),
        ship_plan=_probe(autopilot_module, "ship-plan", status="skipped"),
        ship=_probe(autopilot_module, "ship", status="skipped"),
        ship_requested=False,
    )
    result = autopilot_module.AutopilotResult(
        workspace="/repo",
        tests=_probe(autopilot_module, "test-cache", status="skipped"),
        ship_plan=_probe(autopilot_module, "ship-plan", status="skipped"),
        ship=_probe(autopilot_module, "ship", status="skipped"),
        closeout=closeout,
        policy=policy,
    )

    text = autopilot_module.render_text(result)

    assert "policy: needs_human" in text
    assert "delivery: local_changes" in text
