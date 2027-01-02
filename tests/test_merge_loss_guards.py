"""Tests for the merge-loss guard CI scripts (scripts/ci/).

Each guard is exercised end-to-end as a subprocess against a stub `gh`
binary on PATH, because the guards' whole job is orchestrating gh calls
and exit codes. The positive (guard fires) cases matter most: a guard
whose only tested property is "does not false-positive" can be a silent
no-op and pass — that exact failure shipped once in the client-side
pre-push guard (macOS has no `timeout`; every test passed by doing
nothing). The false-positive cases matter second-most: a guard that
alarms on hygiene trains readers to ignore it.

These are behavioral tests against stubbed responses; the response
SHAPES were separately ground-truthed against the live GitHub API on
2026-08-28 (state values, events payload, timeline ordering, compare
statuses, autoMergeRequest nullability).
"""

import json
import os
import stat
import subprocess
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = REPO_ROOT / "scripts" / "ci"
WORKFLOWS = REPO_ROOT / ".github" / "workflows"

STUB_GH = """#!/usr/bin/env bash
d="$STUB_DATA"
printf '%s\\n' "$*" >> "$d/calls.log"
case "$*" in
  "label create"*) exit 0 ;;
  *"pr list"*"--json number,url,state"*)
    [ -f "$d/pr_list_open.fail" ] && exit 1
    cat "$d/pr_list_open.json" 2>/dev/null || echo "[]" ;;
  "pr list"*)
    [ -f "$d/pr_list.fail" ] && exit 1
    cat "$d/pr_list.json" 2>/dev/null || echo "[]" ;;
  "api repos/"*"/commits/"*"/pulls")
    [ -f "$d/commit_pulls.fail" ] && exit 1
    printf 'x' >> "$d/pulls_calls"
    n=$(wc -c < "$d/pulls_calls" | tr -d ' ')
    if [ -f "$d/commit_pulls_second.json" ] && [ "$n" -ge 2 ]; then
      cat "$d/commit_pulls_second.json"
    else
      cat "$d/commit_pulls.json" 2>/dev/null || echo "[]"
    fi ;;
  "issue list"*)
    cat "$d/issue_list.json" 2>/dev/null || echo "[]" ;;
  "issue create"*) echo "https://github.com/example/repo/issues/999" ;;
  "issue comment"*|"issue edit"*|"issue close"*) exit 0 ;;
  "api repos/"*"/compare/"*)
    [ -f "$d/compare.fail" ] && exit 1
    request="$*"
    spec="${request##*/compare/}"
    anchor="${spec%%...*}"
    target="${spec#*...}"
    [ -f "$d/compare_${anchor}...${target}.fail" ] && exit 1
    [ -f "$d/compare_${anchor}.fail" ] && exit 1
    if [ -f "$d/compare_${anchor}...${target}.json" ]; then
      cat "$d/compare_${anchor}...${target}.json"
    elif [ -f "$d/compare_${anchor}.json" ]; then
      cat "$d/compare_${anchor}.json"
    else
      cat "$d/compare.json" 2>/dev/null || exit 1
    fi ;;
  "api repos/"*"/pulls/"*"/commits?per_page=100&page="*)
    [ -f "$d/pr_commits.fail" ] && exit 1
    case "$*" in
      *"page=1") cat "$d/pr_commits.json" 2>/dev/null || echo "[]" ;;
      *) echo "[]" ;;
    esac ;;
  "api repos/"*"/events?per_page=100&page=1")
    cat "$d/events_page1.json" 2>/dev/null || echo "[]" ;;
  "api repos/"*"/events?per_page=100&page="*) echo "[]" ;;
  "api repos/"*"/timeline?per_page=100&page="*)
    n=$(printf '%s' "$*" | sed -E 's|.*/issues/([0-9]+)/timeline.*|\\1|')
    p=$(printf '%s' "$*" | sed -E 's|.*page=([0-9]+).*|\\1|')
    ([ -f "$d/timeline.fail" ] || [ -f "$d/timeline_$n.fail" ]) && exit 1
    if [ -f "$d/timeline_repeat_$n" ]; then
      cat "$d/timeline_$n.json"
    elif [ -f "$d/timeline_${n}_page${p}.json" ]; then
      cat "$d/timeline_${n}_page${p}.json"
    elif [ "$p" = "1" ]; then
      cat "$d/timeline_$n.json" 2>/dev/null || echo "[]"
    else
      echo "[]"
    fi ;;
  *) echo "stub gh: unhandled: $*" >&2; exit 64 ;;
esac
"""


@pytest.fixture
def guard_env(tmp_path):
    """PATH-front stub gh + isolated data dir + step-summary file."""
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    gh_path = stub_dir / "gh"
    gh_path.write_text(STUB_GH)
    gh_path.chmod(gh_path.stat().st_mode | stat.S_IEXEC)

    data = tmp_path / "data"
    data.mkdir()
    summary = tmp_path / "summary.md"
    summary.touch()

    env = os.environ.copy()
    env["PATH"] = f"{stub_dir}:{env['PATH']}"
    env["STUB_DATA"] = str(data)
    env["GITHUB_STEP_SUMMARY"] = str(summary)
    env["GITHUB_REPOSITORY"] = "example/repo"
    # The orphan guard waits for a not-yet-opened PR before alarming. Every
    # pre-existing case asserts the instantaneous verdict, so the wait is off
    # unless a test opts in; otherwise each firing case would sleep 120s.
    env["ORPHAN_GUARD_PR_GRACE_S"] = "0"
    return env, data, summary


def run_guard(script: str, env: dict, **extra_env) -> subprocess.CompletedProcess:
    env = {**env, **{k: str(v) for k, v in extra_env.items()}}
    return subprocess.run(
        ["python3", str(SCRIPTS / script)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def calls(data: Path) -> str:
    log = data / "calls.log"
    return log.read_text() if log.exists() else ""


MERGED_PR = {
    "number": 10, "state": "MERGED", "mergedAt": "2026-08-01T00:00:00Z",
    "headRefOid": "e" * 40, "url": "u",
}


# --- orphan_push_guard ------------------------------------------------------


def test_orphan_push_fires_on_merged_pr_with_new_commits(guard_env):
    env, data, summary = guard_env
    (data / "pr_list.json").write_text(json.dumps([MERGED_PR]))
    lost = {"sha": "a" * 40, "commit": {"message": "fix: the lost work"}}
    squashed = {"sha": "c" * 40, "commit": {"message": "already squashed"}}
    (data / f"compare_{'e' * 40}.json").write_text(json.dumps({
        "status": "ahead",
        "commits": [lost],
    }))
    (data / "compare_master.json").write_text(json.dumps({
        "status": "ahead", "commits": [squashed, lost],
    }))
    proc = run_guard("orphan_push_guard.py", env, BRANCH="claude/dead-branch", PUSHED_SHA="b" * 40)
    assert proc.returncode == 1, proc.stderr
    log = calls(data)
    assert "issue create" in log
    # Squash safety requires the merged head; base filtering removes only
    # commits already on the default branch.
    assert f"compare/{'e' * 40}...{'b' * 40}" in log
    assert f"compare/master...{'b' * 40}" in log
    assert "cherry-pick " + "a" * 40 in log
    assert "cherry-pick " + "c" * 40 not in log
    assert "ORPHAN PUSH" in summary.read_text()


def test_orphan_push_excludes_default_branch_commits_after_restart(guard_env):
    env, data, summary = guard_env
    (data / "pr_list.json").write_text(json.dumps([MERGED_PR]))
    landed = {"sha": "c" * 40, "commit": {"message": "already on master"}}
    lost = {"sha": "a" * 40, "commit": {"message": "fix: the lost work"}}
    (data / f"compare_{'e' * 40}.json").write_text(json.dumps({
        "status": "diverged", "commits": [landed, lost],
    }))
    (data / "compare_master.json").write_text(json.dumps({
        "status": "ahead", "commits": [lost],
    }))

    proc = run_guard("orphan_push_guard.py", env, BRANCH="claude/restarted", PUSHED_SHA="b" * 40)
    assert proc.returncode == 1, proc.stderr
    log = calls(data)
    assert "cherry-pick " + "a" * 40 in log
    assert "c" * 40 not in log
    assert "ORPHAN PUSH" in summary.read_text()


def test_orphan_push_restart_with_only_default_branch_commits_is_prunable(guard_env):
    env, data, summary = guard_env
    (data / "pr_list.json").write_text(json.dumps([MERGED_PR]))
    landed = {"sha": "c" * 40, "commit": {"message": "already on master"}}
    (data / f"compare_{'e' * 40}.json").write_text(json.dumps({
        "status": "diverged", "commits": [landed],
    }))
    (data / "compare_master.json").write_text(json.dumps({
        "status": "behind", "commits": [],
    }))

    proc = run_guard("orphan_push_guard.py", env, BRANCH="claude/restarted", PUSHED_SHA="b" * 40)
    assert proc.returncode == 0, proc.stderr
    assert "issue create" not in calls(data)
    assert "PRUNABLE" in summary.read_text()


def test_orphan_push_second_compare_failure_is_indeterminate(guard_env):
    env, data, _ = guard_env
    (data / "pr_list.json").write_text(json.dumps([MERGED_PR]))
    (data / f"compare_{'e' * 40}.json").write_text(json.dumps({
        "status": "ahead",
        "commits": [{"sha": "a" * 40, "commit": {"message": "possibly lost"}}],
    }))
    (data / "compare_master.fail").touch()

    proc = run_guard("orphan_push_guard.py", env, BRANCH="claude/restarted", PUSHED_SHA="b" * 40)
    assert proc.returncode == 1, proc.stderr
    log = calls(data)
    assert "INDETERMINATE" in log
    assert "cherry-pick <verify shas first>" in log


@pytest.mark.parametrize("incomplete_anchor", ["head", "base"])
def test_orphan_push_incomplete_compare_is_indeterminate(guard_env, incomplete_anchor):
    env, data, _ = guard_env
    (data / "pr_list.json").write_text(json.dumps([MERGED_PR]))
    lost = {"sha": "a" * 40, "commit": {"message": "possibly lost"}}
    head_commits = [lost]
    base_commits = [lost]
    if incomplete_anchor == "head":
        head_commits = [{"sha": f"{i:040x}"} for i in range(250)]
    else:
        # GitHub returns the most recent 250 commits. The older orphan can
        # therefore be absent from this response even though it is part of
        # the comparison and needs to be recovered.
        base_commits = [{"sha": f"{i:040x}"} for i in range(250)]
    (data / f"compare_{'e' * 40}.json").write_text(json.dumps({
        "status": "ahead", "total_commits": 251 if incomplete_anchor == "head" else 1,
        "commits": head_commits,
    }))
    (data / "compare_master.json").write_text(json.dumps({
        "status": "ahead", "total_commits": 251 if incomplete_anchor == "base" else 1,
        "commits": base_commits,
    }))

    proc = run_guard("orphan_push_guard.py", env, BRANCH="claude/restarted", PUSHED_SHA="b" * 40)
    assert proc.returncode == 1, proc.stderr
    log = calls(data)
    assert "INDETERMINATE" in log
    assert "cherry-pick <verify shas first>" in log
    assert "cherry-pick " + "a" * 40 not in log


def test_orphan_push_prunable_content_is_not_an_alarm(guard_env):
    # The audit's PRUNABLE class: dead branch, but the push adds nothing
    # beyond what the PR landed. Hygiene — must NOT red-X or file.
    env, data, summary = guard_env
    (data / "pr_list.json").write_text(json.dumps([MERGED_PR]))
    (data / "compare.json").write_text(json.dumps({"status": "behind", "commits": []}))
    proc = run_guard("orphan_push_guard.py", env, BRANCH="claude/dead-branch", PUSHED_SHA="b" * 40)
    assert proc.returncode == 0, proc.stderr
    assert "issue create" not in calls(data)
    assert "PRUNABLE" in summary.read_text()


def test_orphan_push_closed_unmerged_compares_against_default_branch(guard_env):
    # Nothing was squashed for a CLOSED-unmerged PR, so the whole unlanded
    # tail is the finding and the anchor is the default branch.
    env, data, _ = guard_env
    (data / "pr_list.json").write_text(json.dumps(
        [{"number": 10, "state": "CLOSED", "mergedAt": None, "headRefOid": "e" * 40, "url": "u"}]
    ))
    (data / "compare.json").write_text(json.dumps({
        "status": "ahead",
        "commits": [{"sha": "a" * 40, "commit": {"message": "unlanded work"}}],
    }))
    proc = run_guard(
        "orphan_push_guard.py", env,
        BRANCH="claude/dead-branch", PUSHED_SHA="b" * 40, DEFAULT_BRANCH="master",
    )
    assert proc.returncode == 1
    assert f"compare/master...{'b' * 40}" in calls(data)


def test_orphan_push_comments_on_existing_finding(guard_env):
    env, data, _ = guard_env
    (data / "pr_list.json").write_text(json.dumps([MERGED_PR]))
    (data / "compare.json").write_text(json.dumps({
        "status": "ahead",
        "commits": [{"sha": "a" * 40, "commit": {"message": "more lost work"}}],
    }))
    (data / "issue_list.json").write_text(json.dumps(
        [{"number": 55, "body": "<!-- finding-fingerprint: orphan-push-guard claude/dead-branch -->\nold"}]
    ))
    proc = run_guard("orphan_push_guard.py", env, BRANCH="claude/dead-branch", PUSHED_SHA="b" * 40)
    assert proc.returncode == 1
    assert "issue comment 55" in calls(data)
    assert "issue create" not in calls(data)


def test_orphan_push_allows_open_pr(guard_env):
    env, data, _ = guard_env
    (data / "pr_list.json").write_text(json.dumps([
        MERGED_PR,
        {"number": 12, "state": "OPEN", "mergedAt": None, "headRefOid": "f" * 40, "url": "u"},
    ]))
    proc = run_guard("orphan_push_guard.py", env, BRANCH="claude/live", PUSHED_SHA="b" * 40)
    assert proc.returncode == 0
    assert "issue create" not in calls(data)


def test_orphan_push_allows_pre_pr_branch(guard_env):
    env, data, _ = guard_env
    (data / "pr_list.json").write_text("[]")
    proc = run_guard("orphan_push_guard.py", env, BRANCH="claude/new", PUSHED_SHA="b" * 40)
    assert proc.returncode == 0
    assert "issue create" not in calls(data)


def test_orphan_push_compare_failure_still_alarms_as_indeterminate(guard_env):
    env, data, _ = guard_env
    (data / "pr_list.json").write_text(json.dumps([MERGED_PR]))
    (data / "compare.fail").touch()
    proc = run_guard("orphan_push_guard.py", env, BRANCH="claude/dead", PUSHED_SHA="b" * 40)
    assert proc.returncode == 1  # dead-branch push is anomalous regardless
    assert "INDETERMINATE" in calls(data)  # ...but the recipe must not blind cherry-pick


def test_orphan_push_suppressed_when_an_open_pr_contains_the_pushed_sha(guard_env):
    """The re-land case: work cherry-picked to a fresh branch is tracked.

    This branch's own PRs are all merged and the push carries unlanded
    commits, so every pre-existing signal says alarm. It is still not a
    strand, because an open PR elsewhere contains the commit.
    """
    env, data, summary = guard_env
    (data / "pr_list.json").write_text(json.dumps([MERGED_PR]))
    (data / "compare.json").write_text(json.dumps({
        "status": "ahead",
        "commits": [{"sha": "a" * 40, "commit": {"message": "docs: the re-landed work"}}],
    }))
    (data / "commit_pulls.json").write_text(json.dumps([{"number": 77, "state": "open"}]))
    proc = run_guard("orphan_push_guard.py", env, BRANCH="claude/reused", PUSHED_SHA="b" * 40)
    assert proc.returncode == 0, proc.stderr
    log = calls(data)
    assert "issue create" not in log
    assert "issue comment" not in log
    assert "tracked, not stranded" in summary.read_text()
    assert "#77" in summary.read_text()


def test_orphan_push_suppressed_when_a_new_pr_opened_on_the_same_branch(guard_env):
    """Branch reuse: the new round's PR is open by the time the guard looks."""
    env, data, summary = guard_env
    (data / "pr_list.json").write_text(json.dumps([MERGED_PR]))
    (data / "compare.json").write_text(json.dumps({
        "status": "ahead",
        "commits": [{"sha": "a" * 40, "commit": {"message": "feat: round two"}}],
    }))
    (data / "pr_list_open.json").write_text(json.dumps([
        {"number": 88, "url": "u", "state": "OPEN"}
    ]))
    proc = run_guard("orphan_push_guard.py", env, BRANCH="claude/reused", PUSHED_SHA="b" * 40)
    assert proc.returncode == 0, proc.stderr
    assert "issue create" not in calls(data)
    assert "#88" in summary.read_text()


def test_orphan_push_does_not_trust_a_merged_row_from_the_open_query(guard_env):
    """A suppression must never rest on a MERGED PR coming back from --state open.

    The guard asks for open PRs but re-checks the state field, so a gh (or a
    stub) that ignores the filter cannot silence a real finding.
    """
    env, data, summary = guard_env
    (data / "pr_list.json").write_text(json.dumps([MERGED_PR]))
    (data / "pr_list_open.json").write_text(json.dumps([MERGED_PR]))
    (data / "compare.json").write_text(json.dumps({
        "status": "ahead",
        "commits": [{"sha": "a" * 40, "commit": {"message": "fix: the lost work"}}],
    }))
    proc = run_guard("orphan_push_guard.py", env, BRANCH="claude/dead", PUSHED_SHA="b" * 40)
    assert proc.returncode == 1, proc.stderr
    assert "ORPHAN PUSH" in summary.read_text()


def test_orphan_push_still_fires_when_the_grace_window_finds_nothing(guard_env):
    """An abandoned push acquires no PR, so the wait only delays the alarm."""
    env, data, summary = guard_env
    (data / "pr_list.json").write_text(json.dumps([MERGED_PR]))
    (data / "compare.json").write_text(json.dumps({
        "status": "ahead",
        "commits": [{"sha": "a" * 40, "commit": {"message": "fix: genuinely stranded"}}],
    }))
    proc = run_guard(
        "orphan_push_guard.py", env,
        BRANCH="claude/dead", PUSHED_SHA="b" * 40,
        ORPHAN_GUARD_PR_GRACE_S="1",
    )
    assert proc.returncode == 1, proc.stderr
    assert "issue create" in calls(data)
    assert "ORPHAN PUSH" in summary.read_text()


def test_orphan_push_suppressed_when_the_pr_opens_during_the_grace_window(guard_env):
    """The race this closes: the PR did not exist when the guard first looked.

    The stub answers empty on the first lookup and returns the PR on the
    second, so this asserts the guard looks AGAIN after an empty first
    answer. The wait between the two is `time.sleep`, in-process and not
    observable from a stub, so the re-check is what is tested here.
    """
    env, data, summary = guard_env
    (data / "pr_list.json").write_text(json.dumps([MERGED_PR]))
    (data / "compare.json").write_text(json.dumps({
        "status": "ahead",
        "commits": [{"sha": "a" * 40, "commit": {"message": "docs: pushed then PR'd"}}],
    }))
    (data / "commit_pulls.json").write_text("[]")
    (data / "commit_pulls_second.json").write_text(
        json.dumps([{"number": 99, "state": "open"}])
    )

    proc = run_guard(
        "orphan_push_guard.py", env,
        BRANCH="claude/reused", PUSHED_SHA="b" * 40,
        ORPHAN_GUARD_PR_GRACE_S="1",
    )
    assert proc.returncode == 0, proc.stderr
    assert "issue create" not in calls(data)
    assert "tracked, not stranded" in summary.read_text()
    assert "#99" in summary.read_text()
    # Two lookups: the one that found nothing, and the one after the wait.
    assert (data / "pulls_calls").read_text() == "xx"


def test_orphan_push_fires_when_the_tracking_lookup_itself_fails(guard_env):
    """Fail-open on the suppression, not on the finding.

    A guard that swallowed its own alarm because a lookup errored would be
    worse than a noisy one, so a failed tracking probe leaves the alarm.
    """
    env, data, summary = guard_env
    (data / "pr_list.json").write_text(json.dumps([MERGED_PR]))
    (data / "compare.json").write_text(json.dumps({
        "status": "ahead",
        "commits": [{"sha": "a" * 40, "commit": {"message": "fix: the lost work"}}],
    }))
    (data / "pr_list_open.fail").touch()
    (data / "commit_pulls.fail").touch()
    proc = run_guard("orphan_push_guard.py", env, BRANCH="claude/dead", PUSHED_SHA="b" * 40)
    assert proc.returncode == 1, proc.stderr
    assert "ORPHAN PUSH" in summary.read_text()


def test_orphan_push_degrades_visibly_on_api_failure(guard_env):
    env, data, summary = guard_env
    (data / "pr_list.fail").touch()
    proc = run_guard("orphan_push_guard.py", env, BRANCH="claude/x", PUSHED_SHA="b" * 40)
    assert proc.returncode == 0  # fail-open
    assert "::warning::" in proc.stdout
    assert "DEGRADED" in summary.read_text()  # ...but never silent


# --- merge_content_check ----------------------------------------------------


def _push_event(branch: str, head: str, created_at: str = "2026-08-01T00:00:00Z") -> dict:
    return {
        "type": "PushEvent",
        "created_at": created_at,
        "payload": {"ref": f"refs/heads/{branch}", "head": head},
    }


def test_content_check_no_contradiction_on_matching_head(guard_env):
    env, data, summary = guard_env
    (data / "events_page1.json").write_text(json.dumps([_push_event("claude/b", "c" * 40)]))
    proc = run_guard(
        "merge_content_check.py", env,
        PR_NUMBER=7, HEAD_BRANCH="claude/b", HEAD_SHA="c" * 40,
        MERGED_AT="2026-08-02T00:00:00Z",
    )
    assert proc.returncode == 0
    assert "no contradiction" in summary.read_text()


def test_content_check_picks_newest_push_by_created_at_not_array_order(guard_env):
    # Live finding 2026-08-28: the events array is id-ordered and within-page
    # created_at inversions are common. The NEWER push (later created_at,
    # later array position) must win; picking the first array match would
    # wrongly "verify" against the older, contained push.
    env, data, summary = guard_env
    (data / "events_page1.json").write_text(json.dumps([
        _push_event("claude/b", "d" * 40, "2026-08-01T10:00:00Z"),  # older, first in array
        _push_event("claude/b", "f" * 40, "2026-08-01T12:00:00Z"),  # newest push
    ]))
    (data / "compare.json").write_text(json.dumps({
        "status": "ahead",
        "html_url": "cmp",
        "commits": [{"sha": "f" * 40, "commit": {"message": "the dropped commit"}}],
    }))
    proc = run_guard(
        "merge_content_check.py", env,
        PR_NUMBER=7, HEAD_BRANCH="claude/b", HEAD_SHA="d" * 40,
        MERGED_AT="2026-08-02T00:00:00Z",
    )
    assert proc.returncode == 1, proc.stderr
    assert f"compare/{'d' * 40}...{'f' * 40}" in calls(data)
    assert "CONTENT MISSING" in summary.read_text()


def test_content_check_fires_when_last_push_missing_from_merge(guard_env):
    env, data, summary = guard_env
    (data / "events_page1.json").write_text(json.dumps([_push_event("claude/b", "d" * 40)]))
    (data / "compare.json").write_text(json.dumps({
        "status": "ahead",
        "html_url": "cmp",
        "commits": [{"sha": "d" * 40, "commit": {"message": "the dropped commit"}}],
    }))
    proc = run_guard(
        "merge_content_check.py", env,
        PR_NUMBER=1610, HEAD_BRANCH="claude/b", HEAD_SHA="c" * 40,
        MERGED_AT="2026-08-02T00:00:00Z",
    )
    assert proc.returncode == 1, proc.stderr
    assert "issue create" in calls(data)
    assert "CONTENT MISSING" in summary.read_text()


def test_content_check_routes_post_merge_push_to_orphan_finding(guard_env):
    # A push AFTER the merge is the orphan mode, not a merge-content loss:
    # it must not be labeled as the #1610 mode, and it must dedup into the
    # orphan-push-guard finding (covers legacy branches without the push guard).
    env, data, summary = guard_env
    (data / "events_page1.json").write_text(json.dumps(
        [_push_event("claude/b", "d" * 40, "2026-08-02T01:00:00Z")]  # after merge
    ))
    proc = run_guard(
        "merge_content_check.py", env,
        PR_NUMBER=7, HEAD_BRANCH="claude/b", HEAD_SHA="c" * 40,
        MERGED_AT="2026-08-02T00:00:00Z",
    )
    assert proc.returncode == 1, proc.stderr
    log = calls(data)
    assert "issue create" in log
    assert "orphan-push-guard claude/b" in log  # guard-1's fingerprint, shared
    assert "1610" not in log  # no false causal attribution
    assert "POST-MERGE PUSH" in summary.read_text()


def test_content_check_accepts_contained_push(guard_env):
    env, data, _ = guard_env
    (data / "events_page1.json").write_text(json.dumps([_push_event("claude/b", "d" * 40)]))
    (data / "compare.json").write_text(json.dumps({"status": "behind", "commits": []}))
    proc = run_guard(
        "merge_content_check.py", env,
        PR_NUMBER=7, HEAD_BRANCH="claude/b", HEAD_SHA="c" * 40,
        MERGED_AT="2026-08-02T00:00:00Z",
    )
    assert proc.returncode == 0
    assert "issue create" not in calls(data)


def test_content_check_degrades_visibly_outside_events_window(guard_env):
    env, data, summary = guard_env
    (data / "events_page1.json").write_text("[]")
    proc = run_guard(
        "merge_content_check.py", env,
        PR_NUMBER=7, HEAD_BRANCH="claude/gone", HEAD_SHA="c" * 40,
        MERGED_AT="2026-08-02T00:00:00Z",
    )
    assert proc.returncode == 0
    assert "DEGRADED" in summary.read_text()
    assert "content-unverified" in summary.read_text()


# Branch reuse (#2384): one branch name carried seven PRs, and the branch's
# newest push was the final head of the EARLIER, already-merged PR. Only
# pushes from the merging PR's own lifetime may be compared.
REUSE_OPENED_AT = "2026-08-01T11:00:00Z"


def test_content_check_ignores_push_from_earlier_pr_on_reused_branch(guard_env):
    # The #2384 shape: the only recorded push predates this PR's opening and
    # is not among its commits, so it belongs to an earlier PR (which merged
    # with exactly that head). Comparing against it would report a dropped
    # push that was never this PR's.
    env, data, summary = guard_env
    (data / "events_page1.json").write_text(json.dumps(
        [_push_event("claude/reused", "d" * 40, "2026-08-01T09:00:00Z")]  # earlier PR's head
    ))
    (data / "pr_commits.json").write_text(json.dumps([{"sha": "c" * 40}]))
    (data / "compare.json").write_text(json.dumps({
        "status": "diverged",
        "html_url": "cmp",
        "commits": [{"sha": "d" * 40, "commit": {"message": "earlier PR's work"}}],
    }))
    proc = run_guard(
        "merge_content_check.py", env,
        PR_NUMBER=2382, HEAD_BRANCH="claude/reused", HEAD_SHA="c" * 40,
        PR_CREATED_AT=REUSE_OPENED_AT, MERGED_AT="2026-08-02T00:00:00Z",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    log = calls(data)
    assert "pulls/2382/commits" in log
    assert "/compare/" not in log
    assert "issue create" not in log and "issue comment" not in log
    text = summary.read_text()
    assert "CONTENT MISSING" not in text
    assert "DEGRADED" in text  # nothing from this PR's lifetime was verified
    assert "reused branch name" in text


def test_content_check_verifies_own_pre_open_push_and_skips_earlier_prs(guard_env):
    # Push-then-open on a reused branch: the newer push that is not among the
    # PR's commits is ignored, and this PR's own pre-open push (in its commit
    # list) is the one verified.
    env, data, summary = guard_env
    (data / "events_page1.json").write_text(json.dumps([
        _push_event("claude/reused", "c" * 40, "2026-08-01T10:00:00Z"),  # this PR's head
        _push_event("claude/reused", "d" * 40, "2026-08-01T10:30:00Z"),  # not in the PR
    ]))
    (data / "pr_commits.json").write_text(json.dumps([{"sha": "b" * 40}, {"sha": "c" * 40}]))
    proc = run_guard(
        "merge_content_check.py", env,
        PR_NUMBER=2382, HEAD_BRANCH="claude/reused", HEAD_SHA="c" * 40,
        PR_CREATED_AT=REUSE_OPENED_AT, MERGED_AT="2026-08-02T00:00:00Z",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "issue create" not in calls(data)
    text = summary.read_text()
    assert "no contradiction" in text
    assert "ignored 1 push(es)" in text


def test_content_check_still_fires_on_genuine_stale_head_with_branch_reuse(guard_env):
    # The #1610 mode survives the lifetime filter: a push AFTER the PR opened
    # that the merged head lacks still fires, even with an earlier PR's push
    # on the same branch name in the feed. In-lifetime pushes are kept by
    # timestamp alone; the PR's commit list (which lacks the dropped commit)
    # must not be consulted for them.
    env, data, summary = guard_env
    (data / "events_page1.json").write_text(json.dumps([
        _push_event("claude/reused", "d" * 40, "2026-08-01T08:00:00Z"),  # earlier PR
        _push_event("claude/reused", "c" * 40, "2026-08-01T10:00:00Z"),  # pre-open, merged head
        _push_event("claude/reused", "f" * 40, "2026-08-01T12:00:00Z"),  # final push, dropped
    ]))
    (data / "pr_commits.json").write_text(json.dumps([{"sha": "c" * 40}]))
    (data / "compare.json").write_text(json.dumps({
        "status": "ahead",
        "html_url": "cmp",
        "commits": [{"sha": "f" * 40, "commit": {"message": "the dropped commit"}}],
    }))
    proc = run_guard(
        "merge_content_check.py", env,
        PR_NUMBER=1610, HEAD_BRANCH="claude/reused", HEAD_SHA="c" * 40,
        PR_CREATED_AT=REUSE_OPENED_AT, MERGED_AT="2026-08-02T00:00:00Z",
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    log = calls(data)
    assert f"compare/{'c' * 40}...{'f' * 40}" in log
    assert "pulls/1610/commits" not in log
    assert "issue create" in log
    assert "CONTENT MISSING" in summary.read_text()


def test_content_check_degrades_when_pr_commit_list_unreadable(guard_env):
    # Every push predates opening and the commit list cannot be read: the
    # guard cannot attribute the pushes, so it reports DEGRADED, not a pass
    # and not a finding.
    env, data, summary = guard_env
    (data / "events_page1.json").write_text(json.dumps(
        [_push_event("claude/reused", "d" * 40, "2026-08-01T09:00:00Z")]
    ))
    (data / "pr_commits.fail").touch()
    proc = run_guard(
        "merge_content_check.py", env,
        PR_NUMBER=2382, HEAD_BRANCH="claude/reused", HEAD_SHA="c" * 40,
        PR_CREATED_AT=REUSE_OPENED_AT, MERGED_AT="2026-08-02T00:00:00Z",
    )
    assert proc.returncode == 0
    assert "issue create" not in calls(data)
    text = summary.read_text()
    assert "DEGRADED" in text
    assert "content-unverified" in text


def test_content_check_post_merge_push_still_routes_with_lifetime_filter(guard_env):
    env, data, summary = guard_env
    (data / "events_page1.json").write_text(json.dumps(
        [_push_event("claude/b", "d" * 40, "2026-08-02T01:00:00Z")]  # after merge
    ))
    proc = run_guard(
        "merge_content_check.py", env,
        PR_NUMBER=7, HEAD_BRANCH="claude/b", HEAD_SHA="c" * 40,
        PR_CREATED_AT=REUSE_OPENED_AT, MERGED_AT="2026-08-02T00:00:00Z",
    )
    assert proc.returncode == 1, proc.stderr
    assert "orphan-push-guard claude/b" in calls(data)
    assert "POST-MERGE PUSH" in summary.read_text()


def test_content_check_workflow_passes_pr_created_at():
    # The lifetime filter depends on this env var; without it the guard falls
    # back to the unfiltered newest push and the #2384 false positive returns.
    parsed = yaml.safe_load((WORKFLOWS / "merge-content-check.yml").read_text())
    step_envs = [step.get("env", {}) for step in parsed["jobs"]["verify"]["steps"]]
    assert any(
        env.get("PR_CREATED_AT") == "${{ github.event.pull_request.created_at }}" for env in step_envs
    )


def _force_push_event(commit_id: str | None, created_at: str) -> dict:
    return {
        "event": "head_ref_force_pushed",
        "commit_id": commit_id,
        "created_at": created_at,
    }


def test_content_check_degrades_when_diverged_push_superseded_by_merged_force_push(guard_env):
    # The #3588 shape: /events lagged behind a rebase force-push whose tip IS
    # the merged head, leaving the pre-rebase PushEvent as newest. Must report
    # DEGRADED (content-unverified), not file a false-alarm ci-finding issue.
    env, data, summary = guard_env
    head = "c" * 40
    pre_rebase = "a" * 40
    (data / "events_page1.json").write_text(json.dumps(
        [_push_event("claude/rebased", pre_rebase, "2026-12-22T01:08:14Z")]
    ))
    (data / f"compare_{head}...{pre_rebase}.json").write_text(json.dumps({
        "status": "diverged",
        "html_url": "cmp",
        "commits": [{"sha": pre_rebase, "commit": {"message": "pre-rebase commit"}}],
    }))
    (data / "timeline_3587.json").write_text(json.dumps([
        _force_push_event(head, "2026-12-22T01:42:06Z"),
    ]))
    proc = run_guard(
        "merge_content_check.py", env,
        PR_NUMBER=3587, HEAD_BRANCH="claude/rebased", HEAD_SHA=head,
        PR_CREATED_AT="2026-12-22T00:00:00Z", MERGED_AT="2026-12-22T02:00:19Z",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    log = calls(data)
    assert "issues/3587/timeline" in log
    assert "issue create" not in log
    assert f"compare/{head}...{head}" not in log  # exact head match skips 2nd compare
    text = summary.read_text()
    assert "DEGRADED" in text
    assert "force-push" in text
    assert "content-unverified" in text
    assert "::warning::" in proc.stdout


def test_content_check_degrades_when_diverged_push_superseded_by_ancestor_force_push(guard_env):
    # The #3876 / #3800 / #3672 shape: multiple force-pushes occurred after the
    # stale pre-rebase PushEvent, followed by normal commits to `head`. The
    # newest pre-merge force-push is an ancestor (`behind`) of `head`. Also
    # exercises reading past a short page 1 (redacted timeline items) onto
    # page 2 and selecting by timestamp rather than array order.
    env, data, summary = guard_env
    head = "c" * 40
    pre_rebase = "a" * 40
    fp_older = "1" * 40
    fp_newest = "2" * 40
    (data / "events_page1.json").write_text(json.dumps(
        [_push_event("grok/rebased", pre_rebase, "2027-01-01T06:56:32Z")]
    ))
    (data / f"compare_{head}...{pre_rebase}.json").write_text(json.dumps({
        "status": "diverged",
        "html_url": "cmp",
        "commits": [{"sha": pre_rebase, "commit": {"message": "pre-rebase commit"}}],
    }))
    (data / f"compare_{head}...{fp_newest}.json").write_text(json.dumps({
        "status": "behind",
        "commits": [],
    }))
    # Short page 1 (<100 items) with older force-push on page 2 after newer on page 1.
    (data / "timeline_3869_page1.json").write_text(json.dumps([
        {"event": "commented", "created_at": "2027-01-01T06:57:00Z"},
        _force_push_event(fp_newest.upper(), "2027-01-01T07:45:13Z"),
    ]))
    (data / "timeline_3869_page2.json").write_text(json.dumps([
        _force_push_event(fp_older, "2027-01-01T06:58:15Z"),
    ]))
    proc = run_guard(
        "merge_content_check.py", env,
        PR_NUMBER=3869, HEAD_BRANCH="grok/rebased", HEAD_SHA=head,
        PR_CREATED_AT="2027-01-01T05:34:24Z", MERGED_AT="2027-01-01T08:10:40Z",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    log = calls(data)
    assert "issue create" not in log
    assert "timeline?per_page=100&page=2" in log
    assert f"compare/{head}...{fp_newest}" in log
    assert f"compare/{head}...{fp_older}" not in log
    text = summary.read_text()
    assert "DEGRADED" in text
    assert "force-push" in text
    assert "content-unverified" in text


def test_content_check_still_fires_when_diverged_push_is_dropped_force_push_with_skew(guard_env):
    # Even if timeline skew exceeds FORCE_PUSH_SKEW_MARGIN for the same push,
    # `fp_sha == last_push` still rejects suppression without a redundant compare.
    env, data, summary = guard_env
    head = "c" * 40
    dropped_fp = "d" * 40
    (data / "events_page1.json").write_text(json.dumps(
        [_push_event("claude/dropped-fp", dropped_fp, "2027-01-01T07:04:46Z")]
    ))
    (data / f"compare_{head}...{dropped_fp}.json").write_text(json.dumps({
        "status": "diverged",
        "html_url": "cmp",
        "commits": [{"sha": dropped_fp, "commit": {"message": "dropped force-push"}}],
    }))
    (data / "timeline_70.json").write_text(json.dumps([
        _force_push_event(dropped_fp.upper(), "2027-01-01T07:05:30Z"),  # >10s later, same SHA
    ]))
    proc = run_guard(
        "merge_content_check.py", env,
        PR_NUMBER=70, HEAD_BRANCH="claude/dropped-fp", HEAD_SHA=head,
        PR_CREATED_AT="2027-01-01T06:00:00Z", MERGED_AT="2027-01-01T08:00:00Z",
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    log = calls(data)
    assert "issues/70/timeline" in log
    assert log.count(f"compare/{head}...{dropped_fp}") == 1
    assert "issue create" in log
    assert "CONTENT MISSING" in summary.read_text()


def test_content_check_still_fires_when_ancestor_force_push_falls_within_skew_window(guard_env):
    # Codex P1 regression: branch was at H, force-reset to ancestor C, then
    # normally pushed to D (diverging from H). Stale H merges so D is genuinely
    # missing, but C's timeline timestamp carries +2s skew over D's PushEvent.
    # Because C != D and C is contained in H, SHA inequality alone would miss
    # this; FORCE_PUSH_SKEW_MARGIN (10s) must preserve the alarm.
    env, data, summary = guard_env
    head = "c" * 40
    ancestor_c = "1" * 40
    dropped_d = "d" * 40
    (data / "events_page1.json").write_text(json.dumps(
        [_push_event("claude/reset-then-push", dropped_d, "2027-01-01T07:00:00Z")]
    ))
    (data / f"compare_{head}...{dropped_d}.json").write_text(json.dumps({
        "status": "diverged",
        "html_url": "cmp",
        "commits": [{"sha": dropped_d, "commit": {"message": "dropped child of C"}}],
    }))
    (data / f"compare_{head}...{ancestor_c}.json").write_text(json.dumps({
        "status": "behind", "commits": [],
    }))
    (data / "timeline_75.json").write_text(json.dumps([
        _force_push_event(ancestor_c, "2027-01-01T07:00:02Z"),  # +2s skew <= 10s margin
    ]))
    proc = run_guard(
        "merge_content_check.py", env,
        PR_NUMBER=75, HEAD_BRANCH="claude/reset-then-push", HEAD_SHA=head,
        PR_CREATED_AT="2027-01-01T06:00:00Z", MERGED_AT="2027-01-01T08:00:00Z",
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    log = calls(data)
    assert "issues/75/timeline" in log
    assert f"compare/{head}...{ancestor_c}" not in log
    assert "issue create" in log
    assert "CONTENT MISSING" in summary.read_text()


def test_content_check_still_fires_when_newest_force_push_is_not_contained(guard_env):
    # Two force-pushes F1 (contained in head, on short page 1) and F2 (dropped,
    # diverged, on page 2). The check must scan past the short page 1, evaluate
    # ONLY the newest force-push F2, and NOT fall back to F1.
    env, data, summary = guard_env
    head = "c" * 40
    stale_pre = "a" * 40
    fp_contained = "1" * 40
    fp_dropped = "2" * 40
    (data / "events_page1.json").write_text(json.dumps(
        [_push_event("claude/two-fp", stale_pre, "2027-01-01T06:00:00Z")]
    ))
    (data / f"compare_{head}...{stale_pre}.json").write_text(json.dumps({
        "status": "diverged",
        "html_url": "cmp",
        "commits": [{"sha": stale_pre, "commit": {"message": "stale"}}],
    }))
    (data / f"compare_{head}...{fp_contained}.json").write_text(json.dumps({
        "status": "behind", "commits": [],
    }))
    (data / f"compare_{head}...{fp_dropped}.json").write_text(json.dumps({
        "status": "diverged", "commits": [{"sha": fp_dropped}],
    }))
    (data / "timeline_71_page1.json").write_text(json.dumps([
        _force_push_event(fp_contained, "2027-01-01T06:30:00Z"),
    ]))
    (data / "timeline_71_page2.json").write_text(json.dumps([
        _force_push_event(fp_dropped, "2027-01-01T07:30:00Z"),
    ]))
    proc = run_guard(
        "merge_content_check.py", env,
        PR_NUMBER=71, HEAD_BRANCH="claude/two-fp", HEAD_SHA=head,
        PR_CREATED_AT="2027-01-01T05:00:00Z", MERGED_AT="2027-01-01T08:00:00Z",
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    log = calls(data)
    assert "timeline?per_page=100&page=2" in log
    assert f"compare/{head}...{fp_dropped}" in log
    assert f"compare/{head}...{fp_contained}" not in log
    assert "issue create" in log
    assert "CONTENT MISSING" in summary.read_text()


def test_content_check_still_fires_when_newest_force_push_has_null_commit_id(guard_env):
    # A newer force-push with null commit_id must NOT be filtered out before
    # selecting the newest event; otherwise an older contained force-push would
    # wrongly suppress the alarm.
    env, data, summary = guard_env
    head = "c" * 40
    stale_pre = "a" * 40
    (data / "events_page1.json").write_text(json.dumps(
        [_push_event("claude/null-fp", stale_pre, "2027-01-01T06:00:00Z")]
    ))
    (data / f"compare_{head}...{stale_pre}.json").write_text(json.dumps({
        "status": "diverged",
        "html_url": "cmp",
        "commits": [{"sha": stale_pre, "commit": {"message": "stale"}}],
    }))
    (data / "timeline_72.json").write_text(json.dumps([
        _force_push_event(head, "2027-01-01T06:30:00Z"),
        _force_push_event(None, "2027-01-01T07:30:00Z"),
    ]))
    proc = run_guard(
        "merge_content_check.py", env,
        PR_NUMBER=72, HEAD_BRANCH="claude/null-fp", HEAD_SHA=head,
        PR_CREATED_AT="2027-01-01T05:00:00Z", MERGED_AT="2027-01-01T08:00:00Z",
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "issue create" in calls(data)
    assert "CONTENT MISSING" in summary.read_text()


@pytest.mark.parametrize(
    "case",
    [
        "timeline_fail",
        "timeline_truncated",
        "non_list_timeline",
        "non_dict_timeline_item",
        "unparseable_fp_ts",
        "naive_fp_ts",
        "fp_before_push",
        "fp_equal_push",
        "fp_at_skew_margin_boundary",
        "post_merge_fp_only",
        "pre_merge_then_post_merge_fp",
        "missing_merged_at",
        "second_compare_fail",
    ],
)
def test_content_check_force_push_suppression_fails_closed(guard_env, case):
    env, data, summary = guard_env
    head = "c" * 40
    stale_pre = "a" * 40
    fp_ancestor = "2" * 40
    (data / "events_page1.json").write_text(json.dumps(
        [_push_event("claude/fail-closed", stale_pre, "2027-01-01T06:00:00Z")]
    ))
    (data / f"compare_{head}...{stale_pre}.json").write_text(json.dumps({
        "status": "diverged",
        "html_url": "cmp",
        "commits": [{"sha": stale_pre, "commit": {"message": "stale"}}],
    }))
    merged_at = "2027-01-01T08:00:00Z"
    if case == "timeline_fail":
        (data / "timeline_73.fail").touch()
    elif case == "timeline_truncated":
        full_page = [{"event": "commented", "created_at": "2027-01-01T06:10:00Z"}] * 99
        full_page.append(_force_push_event(head, "2027-01-01T07:00:00Z"))
        (data / "timeline_73.json").write_text(json.dumps(full_page))
        (data / "timeline_repeat_73").touch()
    elif case == "non_list_timeline":
        (data / "timeline_73.json").write_text(json.dumps({"message": "unexpected"}))
    elif case == "non_dict_timeline_item":
        (data / "timeline_73.json").write_text(json.dumps([
            "corrupted",
            _force_push_event(head, "2027-01-01T07:00:00Z"),
        ]))
    elif case == "unparseable_fp_ts":
        (data / "timeline_73.json").write_text(json.dumps([
            _force_push_event(head, "2027-01-01T07:00:00Z"),
            _force_push_event("9" * 40, "not-a-timestamp"),
        ]))
    elif case == "naive_fp_ts":
        (data / "timeline_73.json").write_text(json.dumps([
            _force_push_event(head, "2027-01-01T07:00:00"),
        ]))
    elif case == "fp_before_push":
        (data / "timeline_73.json").write_text(json.dumps([
            _force_push_event(head, "2027-01-01T05:59:59Z"),
        ]))
    elif case == "fp_equal_push":
        (data / "timeline_73.json").write_text(json.dumps([
            _force_push_event(head, "2027-01-01T06:00:00Z"),
        ]))
    elif case == "fp_at_skew_margin_boundary":
        (data / "timeline_73.json").write_text(json.dumps([
            _force_push_event(head, "2027-01-01T06:00:10Z"),  # exactly 10s == margin
        ]))
    elif case == "post_merge_fp_only":
        (data / "timeline_73.json").write_text(json.dumps([
            _force_push_event(head, "2027-01-01T08:05:00Z"),  # after merge
        ]))
    elif case == "pre_merge_then_post_merge_fp":
        # An earlier contained force-push must NOT win when a newer force-push
        # stamped after merged_at (e.g. merge-adjacent skew or post-merge) exists.
        (data / "timeline_73.json").write_text(json.dumps([
            _force_push_event(head, "2027-01-01T07:00:00Z"),
            _force_push_event("9" * 40, "2027-01-01T08:00:01Z"),
        ]))
    elif case == "missing_merged_at":
        merged_at = ""
        (data / "timeline_73.json").write_text(json.dumps([
            _force_push_event(head, "2027-01-01T07:00:00Z"),
        ]))
    elif case == "second_compare_fail":
        (data / "timeline_73.json").write_text(json.dumps([
            _force_push_event(fp_ancestor, "2027-01-01T07:00:00Z"),
        ]))
        (data / f"compare_{head}...{fp_ancestor}.fail").touch()

    proc = run_guard(
        "merge_content_check.py", env,
        PR_NUMBER=73, HEAD_BRANCH="claude/fail-closed", HEAD_SHA=head,
        PR_CREATED_AT="2027-01-01T05:00:00Z", MERGED_AT=merged_at,
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "issue create" in calls(data)
    assert "CONTENT MISSING" in summary.read_text()


def test_content_check_ahead_status_never_suppressed_by_force_push(guard_env):
    # `ahead` means head_sha IS an ancestor of last_push — strictly newer work
    # was dropped, so the force-push check must not run at all.
    env, data, summary = guard_env
    head = "c" * 40
    dropped = "f" * 40
    (data / "events_page1.json").write_text(json.dumps(
        [_push_event("claude/ahead", dropped, "2027-01-01T06:00:00Z")]
    ))
    (data / f"compare_{head}...{dropped}.json").write_text(json.dumps({
        "status": "ahead",
        "html_url": "cmp",
        "commits": [{"sha": dropped, "commit": {"message": "dropped commit"}}],
    }))
    (data / "timeline_74.json").write_text(json.dumps([
        _force_push_event(head, "2027-01-01T07:00:00Z"),
    ]))
    proc = run_guard(
        "merge_content_check.py", env,
        PR_NUMBER=74, HEAD_BRANCH="claude/ahead", HEAD_SHA=head,
        PR_CREATED_AT="2027-01-01T05:00:00Z", MERGED_AT="2027-01-01T08:00:00Z",
    )
    assert proc.returncode == 1, proc.stdout + proc.stderr
    assert "timeline" not in calls(data)
    assert "issue create" in calls(data)
    assert "CONTENT MISSING" in summary.read_text()


# --- automerge_disarm_detector ----------------------------------------------


def test_disarm_detector_reports_disarmed_pr(guard_env):
    env, data, summary = guard_env
    (data / "pr_list.json").write_text(json.dumps([
        {"number": 20, "title": "stranded one", "isDraft": False, "autoMergeRequest": None, "labels": [], "url": "u20"},
        {"number": 21, "title": "armed one", "isDraft": False, "autoMergeRequest": {"enabledAt": "x"}, "labels": [], "url": "u21"},
        {"number": 22, "title": "draft one", "isDraft": True, "autoMergeRequest": None, "labels": [], "url": "u22"},
    ]))
    (data / "timeline_20.json").write_text(json.dumps([
        {"event": "auto_merge_enabled", "created_at": "2026-08-01T00:00:00Z"},
        {"event": "auto_merge_disabled", "created_at": "2026-08-02T00:00:00Z"},
    ]))
    proc = run_guard("automerge_disarm_detector.py", env)
    assert proc.returncode == 0, proc.stderr
    log = calls(data)
    assert "issue create" in log
    assert "#20" in log
    assert "#21" not in log  # currently armed: not a finding
    # never-armed PRs (no auto-merge events) are the draft-contract normal state
    assert "timeline" in log  # it actually looked


def test_disarm_detector_honors_hold_label(guard_env):
    env, data, summary = guard_env
    (data / "pr_list.json").write_text(json.dumps([
        {"number": 20, "title": "deliberate hold", "isDraft": False, "autoMergeRequest": None,
         "labels": [{"name": "automerge-hold"}], "url": "u"},
    ]))
    proc = run_guard("automerge_disarm_detector.py", env)
    assert proc.returncode == 0
    log = calls(data)
    assert "timeline" not in log  # suppressed before the timeline read
    assert "issue create" not in log


def test_disarm_detector_truncated_timeline_is_unverifiable_not_healthy(guard_env):
    # A timeline longer than the page cap must land in UNVERIFIABLE — a
    # stale auto_merge_enabled inside the read window must not win.
    env, data, _ = guard_env
    (data / "pr_list.json").write_text(json.dumps([
        {"number": 23, "title": "very long PR", "isDraft": False, "autoMergeRequest": None, "labels": [], "url": "u"},
    ]))
    full_page = [{"event": "commented", "created_at": "2026-08-01T00:00:00Z"}] * 99
    full_page.append({"event": "auto_merge_enabled", "created_at": "2026-08-01T01:00:00Z"})
    (data / "timeline_23.json").write_text(json.dumps(full_page))  # always 100 items
    (data / "timeline_repeat_23").touch()  # stub serves it for every page
    proc = run_guard("automerge_disarm_detector.py", env)
    assert proc.returncode == 0, proc.stderr
    log = calls(data)
    assert "issue create" in log
    assert "UNKNOWN" in log  # listed as unverifiable in the tracking issue


def test_disarm_detector_closes_tracker_when_clear(guard_env):
    env, data, _ = guard_env
    (data / "pr_list.json").write_text(json.dumps([
        {"number": 30, "title": "never armed", "isDraft": False, "autoMergeRequest": None, "labels": [], "url": "u"},
    ]))
    (data / "timeline_30.json").write_text("[]")
    (data / "issue_list.json").write_text(json.dumps(
        [{"number": 60, "body": "<!-- finding-fingerprint: automerge-disarm-detector -->\nold"}]
    ))
    proc = run_guard("automerge_disarm_detector.py", env)
    assert proc.returncode == 0
    assert "issue close 60" in calls(data)


def test_disarm_detector_updates_tracker_in_place(guard_env):
    env, data, _ = guard_env
    (data / "pr_list.json").write_text(json.dumps([
        {"number": 20, "title": "still stranded", "isDraft": False, "autoMergeRequest": None, "labels": [], "url": "u"},
    ]))
    (data / "timeline_20.json").write_text(json.dumps(
        [{"event": "auto_merge_disabled", "created_at": "2026-08-02T00:00:00Z"}]
    ))
    (data / "issue_list.json").write_text(json.dumps(
        [{"number": 61, "body": "<!-- finding-fingerprint: automerge-disarm-detector -->\nold"}]
    ))
    proc = run_guard("automerge_disarm_detector.py", env)
    assert proc.returncode == 0
    log = calls(data)
    assert "issue edit 61" in log
    assert "issue create" not in log


# --- workflow files ---------------------------------------------------------


def test_orphan_push_guard_covers_the_client_branch_registry():
    registry = REPO_ROOT / "scripts/dev/agent_branch_prefixes.txt"
    prefixes = registry.read_text().splitlines()
    workflow = yaml.safe_load((WORKFLOWS / "orphan-push-guard.yml").read_text())
    events = workflow.get("on") or workflow[True]  # YAML 1.1 parses 'on' as True
    assert events["push"]["branches"] == [f"{prefix}/**" for prefix in prefixes]


@pytest.mark.parametrize(
    "workflow", ["orphan-push-guard.yml", "merge-content-check.yml", "automerge-disarm.yml"]
)
def test_workflow_parses_and_is_github_token_only(workflow):
    text = (WORKFLOWS / workflow).read_text()
    parsed = yaml.safe_load(text)
    assert "jobs" in parsed
    # execution-cost policy: GITHUB_TOKEN wired, no metered API keys
    assert "github.token" in text
    assert "ANTHROPIC" not in text and "OPENAI" not in text
