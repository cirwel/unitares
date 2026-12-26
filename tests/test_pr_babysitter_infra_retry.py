"""Tests for unassigned-runner infra failure classification and pr-babysitter backoff retries."""

from __future__ import annotations

import importlib.util
import shutil
import time
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parent.parent
CLASSIFIER_PATH = REPO / "scripts/ops/classify_infra_failure.py"
NOT_ACQUIRED = "The job was not acquired by Runner of type hosted even after multiple attempts"

spec = importlib.util.spec_from_file_location("classify_infra_failure", CLASSIFIER_PATH)
assert spec is not None and spec.loader is not None
classifier = importlib.util.module_from_spec(spec)
spec.loader.exec_module(classifier)


def _job(
    name: str,
    conclusion: str = "success",
    runner_id: int | None = 7,
    steps: tuple | None = ({"name": "x"},),
    jid: int = 1,
) -> dict[str, Any]:
    return {
        "id": jid,
        "name": name,
        "conclusion": conclusion,
        # Intentionally differ check-run id from job id to verify URL parsing.
        "check_run_url": f"https://api.github.com/repos/o/r/check-runs/{jid + 900}",
        "runner_id": runner_id,
        "steps": list(steps) if steps is not None else None,
    }


class FakeGitHub:
    def __init__(self) -> None:
        self.run: dict[str, Any] = {
            "id": 77,
            "head_sha": "sha9",
            "status": "completed",
            "conclusion": "failure",
            "event": "pull_request",
            "workflow_id": 9,
            "head_branch": "gemini/fix",
            "run_attempt": 2,
            "updated_at": "2026-12-25T10:00:00Z",
        }
        self.mac = _job("macos platform tests", "cancelled", None, (), jid=2)
        self.jobs = [_job("smoke"), self.mac, _job("test (3.12)", "failure", jid=3)]
        self.total: Any = None
        self.notes: list[dict[str, Any]] = [{"message": NOT_ACQUIRED}]
        self.newest: Any = 77

    def get(self, _api: str, path: str) -> Any:
        if "/annotations" in path:
            assert path == "repos/o/r/check-runs/902/annotations?per_page=100"
            return self.notes
        if "/jobs?" in path:
            return {"total_count": self.total if self.total is not None else len(self.jobs), "jobs": self.jobs}
        if "/workflows/9/runs?" in path:
            return {"workflow_runs": [{"id": self.newest}]}
        assert path == "repos/o/r/actions/runs/77"
        return self.run


@pytest.fixture
def fake_gh(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    fg = FakeGitHub()
    monkeypatch.setattr(classifier, "_gh_json", fg.get)
    return fg


def test_classifier_identifies_unassigned_macos_runner_and_emits_epoch(fake_gh: FakeGitHub, capsys: pytest.CaptureFixture[str]) -> None:
    rc, epoch = classifier.classify("o/r", "77", "sha9", ci_grace_sec=120, now_epoch=1_800_000_000)
    assert rc == 0 and epoch > 0
    assert classifier.main(["--repo", "o/r", "--run-id", "77", "--head", "sha9", "--ci-grace-sec", "0"]) == 0
    assert capsys.readouterr().out.strip() == str(epoch)


def test_classifier_active_run_returns_exit_2(fake_gh: FakeGitHub) -> None:
    for st in ("queued", "in_progress", "waiting", "pending", "requested"):
        for attempt in (1, 2):
            fake_gh.run.update(status=st, conclusion=None, run_attempt=attempt)
            assert classifier.classify("o/r", "77", "sha9")[0] == 2


def test_classifier_defers_attempt_1_during_ci_fast_retry_grace(fake_gh: FakeGitHub) -> None:
    failed_epoch = classifier._parse_iso_epoch(fake_gh.run["updated_at"])
    fake_gh.run["run_attempt"] = 1
    assert classifier.classify("o/r", "77", "sha9", ci_grace_sec=120, now_epoch=failed_epoch + 30) == (2, 0)
    assert classifier.classify("o/r", "77", "sha9", ci_grace_sec=120, now_epoch=failed_epoch + 180) == (0, failed_epoch)


def test_classifier_main_returns_transient_exit_3_on_gh_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_args: str) -> Any:
        raise classifier.TransientClassifyError("gh failed")

    monkeypatch.setattr(classifier, "_gh_json", boom)
    assert classifier.main(["--repo", "o/r", "--run-id", "77", "--head", "sha9"]) == 3


@pytest.mark.parametrize(
    "mutate",
    [
        lambda g: g.run.update(id=None),
        lambda g: g.run.update(head_sha="other"),
        lambda g: g.run.update(event="merge_group"),
        lambda g: g.jobs.append(_job("smoke", "failure", jid=4)),
        lambda g: g.jobs.append(_job("macos platform tests", "cancelled", None, (), jid=5)),
        lambda g: g.mac.update(conclusion="failure", runner_id=7, steps=[{"name": "pytest"}]),
        lambda g: g.mac.update(runner_id=7),
        lambda g: g.mac.update(steps=[{"name": "Checkout"}]),
        lambda g: g.mac.update(steps=None),
        lambda g: g.notes.clear(),
        lambda g: g.jobs.remove(g.mac),
        lambda g: setattr(g, "newest", 88),
        lambda g: setattr(g, "total", 101),
        lambda g: setattr(g, "total", True),
        lambda g: g.mac.update(check_run_url="https://api.github.com/repos/evil/other/check-runs/902"),
        lambda g: g.mac.update(check_run_url="https://evil.example/repos/o/r/check-runs/902"),
    ],
    ids=[
        "missing-run-id",
        "wrong-head",
        "merge-group",
        "other-job-failed",
        "multiple-macos-jobs",
        "macos-test-failed",
        "had-runner",
        "had-steps",
        "steps-none",
        "manual-cancel-no-annotation",
        "no-macos-job",
        "superseded-run",
        "truncated-jobs",
        "bool-total-count",
        "wrong-repo-check-run-url",
        "unanchored-check-run-host",
    ],
)
def test_classifier_fails_closed_on_every_non_starvation_case(fake_gh: FakeGitHub, mutate) -> None:
    mutate(fake_gh)
    assert classifier.classify("o/r", "77", "sha9", ci_grace_sec=0) == (1, 0)


@pytest.mark.skipif(shutil.which("jq") is None or shutil.which("bash") is None, reason="needs bash and jq")
def test_pr_babysitter_infra_retry_backoff_behind_guard_and_exhaustion(tmp_path: Path) -> None:
    q_spec = importlib.util.spec_from_file_location("test_pr_babysitter_queue", REPO / "tests/test_pr_babysitter_queue.py")
    assert q_spec is not None and q_spec.loader is not None
    qmod = importlib.util.module_from_spec(q_spec)
    q_spec.loader.exec_module(qmod)

    work_ops = tmp_path / "ops"
    work_ops.mkdir()
    script_copy = work_ops / "pr-babysitter.sh"
    shutil.copy2(REPO / "scripts/ops/pr-babysitter.sh", script_copy)
    mode_file = tmp_path / "classifier_mode"
    (work_ops / "classify_infra_failure.py").write_text(
        "import pathlib, sys\n"
        f"parts = pathlib.Path({str(mode_file)!r}).read_text().strip().split()\n"
        "rc = int(parts[0])\n"
        "if rc == 0 and len(parts) > 1: print(parts[1])\n"
        "sys.exit(rc)\n"
    )

    old_script = qmod.SCRIPT
    old_fake_gh = qmod.FAKE_GH
    qmod.SCRIPT = script_copy
    qmod.FAKE_GH = qmod.FAKE_GH.replace(
        'echo "fake gh refused: $pattern" >&2;',
        'if [ -f "$d/fail_stderr" ]; then cat "$d/fail_stderr" >&2; else echo "fake gh refused: $pattern" >&2; fi;',
    )
    try:
        subs = (
            "t1_initial_backoff", "t1_initial_backoff_behind", "t1_initial_backoff_behind_pending",
            "t1_retry1", "t2_backoff_behind", "t3_exp_backoff_retry2", "t3_behind_elapsed_serial",
            "t3c_pending_yields", "t3d_pending_behind_yields", "t4_exhausted_behind",
            "t4b_exhausted_behind_transient_err", "t4c_unreadable_escalates", "t5_partial_rollup_keeps_budget", "t6_inprog_yields",
            "t6b_403_refusal_counts", "t6c_already_in_progress_rollback", "t7_real_macos_failure",
            "t8_retried_recovers_macos", "t9_corrupt_state", "t10_max_zero",
            "t11_declared_with_review_fail", "t12_dry_run", "t13_clear_on_success", "t14_bad_octal",
        )
        for sub in subs:
            (tmp_path / sub).mkdir()

        state_file = tmp_path / "t1_retry1" / "state" / "approvals"
        retries_file = tmp_path / "t1_retry1" / "state" / "approvals.infra-retries"
        obs_file = tmp_path / "t4_exhausted_behind" / "obs.jsonl"
        tl1 = qmod._timeline(labelled_min_ago=12, pushed_min_ago=20)
        tl2 = qmod._timeline(labelled_min_ago=8, pushed_min_ago=20)
        labelled_ts = [e["created_at"] for e in tl1 if e.get("event") == "labeled"][-1]
        macos_cancel = [
            qmod._check("smoke", "SUCCESS", run=77),
            qmod._check("macos platform tests", "CANCELLED", run=77),
            qmod._check("test (3.12)", "FAILURE", run=77),
        ]

        # Tick 1a (failure completed only 10m ago): initial 20m backoff holds BEFORE retry 1,
        # both when BLOCKED and when BEHIND (with 0 persisted attempts)!
        now0 = int(time.time())
        mode_file.write_text(f"0 {now0 - 600}\n")
        calls, out = qmod._run(
            tmp_path / "t1_initial_backoff",
            [qmod._pr(1, state="BLOCKED", checks=macos_cancel), qmod._pr(2)],
            timelines={1: tl1, 2: tl2},
            PR_QUEUE_STATE_FILE=str(state_file),
            PR_QUEUE_INFRA_RETRY_MAX="3",
            PR_QUEUE_INFRA_RETRY_BACKOFF_MIN="20",
        )
        assert calls == [qmod._arm(2)]
        assert "backoff" in out and "retry 1 of 3" in out

        calls, out = qmod._run(
            tmp_path / "t1_initial_backoff_behind",
            [qmod._pr(1, state="BEHIND", checks=macos_cancel), qmod._pr(2)],
            timelines={1: tl1, 2: tl2},
            PR_QUEUE_STATE_FILE=str(state_file),
            PR_QUEUE_INFRA_RETRY_MAX="3",
            PR_QUEUE_INFRA_RETRY_BACKOFF_MIN="20",
        )
        assert calls == [qmod._arm(2)]
        assert "backoff" in out and "retry 1 of 3" in out

        # Tick 1a-pending (BEHIND + 0 attempts + unrelated pending check): waits/yields instead of update-branch!
        calls, _ = qmod._run(
            tmp_path / "t1_initial_backoff_behind_pending",
            [qmod._pr(1, state="BEHIND", checks=[*macos_cancel, qmod._check("other", "", status="IN_PROGRESS")]), qmod._pr(2)],
            timelines={1: tl1, 2: tl2},
            PR_QUEUE_STATE_FILE=str(state_file),
            PR_QUEUE_INFRA_RETRY_MAX="3",
            PR_QUEUE_INFRA_RETRY_BACKOFF_MIN="20",
        )
        assert calls == [qmod._arm(2)]

        # Tick 1b (failure >20m ago): persists attempt 1 (+40m fallback for retry 2), reruns WITHOUT merge-retried,
        # AND yields queue slot so #2 still arms.
        mode_file.write_text(f"0 {now0 - 1500}\n")
        calls, out = qmod._run(
            tmp_path / "t1_retry1",
            [qmod._pr(1, state="BLOCKED", checks=macos_cancel), qmod._pr(2)],
            timelines={1: tl1, 2: tl2},
            PR_QUEUE_STATE_FILE=str(state_file),
            PR_QUEUE_INFRA_RETRY_MAX="3",
            PR_QUEUE_INFRA_RETRY_BACKOFF_MIN="20",
        )
        assert calls == ["run rerun 77 --failed -R o/r", qmod._arm(2)]
        assert "without merge-retried" in out
        parts = retries_file.read_text().strip().split()
        assert parts[0] == "1" and parts[1] == labelled_ts and parts[2] == "1"
        next_at_1 = int(parts[3])
        assert now0 + 2350 <= next_at_1 <= now0 + 2500

        # Tick 2 (in backoff AND BEHIND after #2 merged): MUST NOT call update-branch; yields to #2.
        calls, out = qmod._run(
            tmp_path / "t2_backoff_behind",
            [qmod._pr(1, state="BEHIND", checks=macos_cancel), qmod._pr(2)],
            timelines={1: tl1, 2: tl2},
            PR_QUEUE_STATE_FILE=str(state_file),
            PR_QUEUE_INFRA_RETRY_MAX="3",
            PR_QUEUE_INFRA_RETRY_BACKOFF_MIN="20",
        )
        assert calls == [qmod._arm(2)]
        assert "backoff" in out

        # Tick 3 (recorded next_at passed, BUT failure completed only 25m ago < 40m for retry 2 -> cooldown holds;
        # once failure is >40m old, attempt 2 fires with 80m fallback for retry 3!).
        retries_file.write_text(f"1 {labelled_ts} 1 {now0 - 60}\n")
        mode_file.write_text(f"0 {now0 - 1500}\n")
        calls, out = qmod._run(
            tmp_path / "t3_exp_backoff_retry2",
            [qmod._pr(1, state="BLOCKED", checks=macos_cancel), qmod._pr(2)],
            timelines={1: tl1, 2: tl2},
            PR_QUEUE_STATE_FILE=str(state_file),
            PR_QUEUE_INFRA_RETRY_MAX="3",
            PR_QUEUE_INFRA_RETRY_BACKOFF_MIN="20",
        )
        assert calls == [qmod._arm(2)]
        assert "backoff" in out and "retry 2 of 3" in out

        mode_file.write_text(f"0 {now0 - 2700}\n")
        (tmp_path / "t3b").mkdir()
        calls, _ = qmod._run(
            tmp_path / "t3b",
            [qmod._pr(1, state="BLOCKED", checks=macos_cancel), qmod._pr(2)],
            timelines={1: tl1, 2: tl2},
            PR_QUEUE_STATE_FILE=str(state_file),
            PR_QUEUE_INFRA_RETRY_MAX="3",
            PR_QUEUE_INFRA_RETRY_BACKOFF_MIN="20",
        )
        assert calls == ["run rerun 77 --failed -R o/r", qmod._arm(2)]
        parts2 = retries_file.read_text().strip().split()
        assert parts2[2] == "2"
        # Next retry (attempt 3) uses 80m (4800s) exponential doubling backoff!
        assert now0 + 4750 <= int(parts2[3]) <= now0 + 4900

        # Tick 3b-serial (TWO BEHIND PRs with elapsed infra backoff): serializes update-branch to ONE per tick!
        tl3 = qmod._timeline(labelled_min_ago=6, pushed_min_ago=20)
        retries_file.write_text(f"1 {labelled_ts} 1 {now0 - 60}\n")
        calls, _ = qmod._run(
            tmp_path / "t3_behind_elapsed_serial",
            [
                qmod._pr(1, state="BEHIND", checks=macos_cancel),
                qmod._pr(2, state="BEHIND", checks=macos_cancel),
                qmod._pr(3),
            ],
            timelines={1: tl1, 2: tl2, 3: tl3},
            PR_QUEUE_STATE_FILE=str(state_file),
            PR_QUEUE_INFRA_RETRY_MAX="3",
            PR_QUEUE_INFRA_RETRY_BACKOFF_MIN="20",
        )
        assert calls == ["pr update-branch 1 -R o/r"]

        # Tick 3c/3d (active infra retry now QUEUED with failed=0, pending>0): MUST yield slot instead of
        # arming (BLOCKED) or overwriting the in-flight head via update-branch (BEHIND)!
        macos_pending = [
            qmod._check("smoke", "SUCCESS", run=77),
            qmod._check("macos platform tests", "", status="QUEUED", run=77),
        ]
        calls, out = qmod._run(
            tmp_path / "t3c_pending_yields",
            [qmod._pr(1, state="BLOCKED", checks=macos_pending), qmod._pr(2)],
            timelines={1: tl1, 2: tl2},
            PR_QUEUE_STATE_FILE=str(state_file),
            PR_QUEUE_INFRA_RETRY_MAX="3",
        )
        assert calls == [qmod._arm(2)]
        assert "still pending; trying next PR" in out

        calls, out = qmod._run(
            tmp_path / "t3d_pending_behind_yields",
            [qmod._pr(1, state="BEHIND", checks=macos_pending), qmod._pr(2)],
            timelines={1: tl1, 2: tl2},
            PR_QUEUE_STATE_FILE=str(state_file),
            PR_QUEUE_INFRA_RETRY_MAX="3",
        )
        assert calls == [qmod._arm(2)]
        assert "still pending; trying next PR" in out

        # Tick 4 (exhausted AND BEHIND): MUST NOT call update-branch; posts infra-exhausted + observation!
        retries_file.write_text(f"1 {labelled_ts} 3 0\n")
        calls, _ = qmod._run(
            tmp_path / "t4_exhausted_behind",
            [qmod._pr(1, state="BEHIND", checks=macos_cancel), qmod._pr(2)],
            timelines={1: tl1, 2: tl2},
            PR_QUEUE_STATE_FILE=str(state_file),
            PR_QUEUE_OBSERVATIONS_FILE=str(obs_file),
            PR_QUEUE_INFRA_RETRY_MAX="3",
            PR_QUEUE_NOTIFY="1",
        )
        notices = qmod._notices(calls)
        assert len(notices) == 1 and "infra-exhausted" in notices[0]
        assert [c for c in calls if c not in notices] == [qmod._arm(2)]
        _tick, obs = qmod._read_obs(obs_file)
        row = next(o for o in obs if o["pr_number"] == 1)
        assert row["category"] == "automation_broken" and row["reason_key"] == "infra-exhausted"

        # Tick 4b/4c (exhausted + BEHIND + classifier transient API error exit 3): MUST NOT fall through
        # to update-branch or merge-retried; defers quietly, then escalates with one notice at UNREADABLE_TICKS!
        mode_file.write_text("3\n")
        calls, out = qmod._run(
            tmp_path / "t4b_exhausted_behind_transient_err",
            [qmod._pr(1, state="BEHIND", checks=macos_cancel), qmod._pr(2)],
            timelines={1: tl1, 2: tl2},
            PR_QUEUE_STATE_FILE=str(state_file),
            PR_QUEUE_INFRA_RETRY_MAX="3",
            PR_QUEUE_UNREADABLE_TICKS="2",
            PR_QUEUE_NOTIFY="1",
        )
        assert calls == [qmod._arm(2)]
        assert "temporarily unreadable on run 77 (1 of 2)" in out

        calls, out = qmod._run(
            tmp_path / "t4c_unreadable_escalates",
            [qmod._pr(1, state="BEHIND", checks=macos_cancel), qmod._pr(2)],
            timelines={1: tl1, 2: tl2},
            PR_QUEUE_STATE_FILE=str(state_file),
            PR_QUEUE_INFRA_RETRY_MAX="3",
            PR_QUEUE_UNREADABLE_TICKS="2",
            PR_QUEUE_NOTIFY="1",
        )
        notices = qmod._notices(calls)
        assert len(notices) == 1 and "infra-unreadable" in notices[0] and "across 2 consecutive checks" in notices[0]
        assert [c for c in calls if c not in notices] == [qmod._arm(2)]
        (state_file.parent / "approvals.unreadable").unlink(missing_ok=True)
        mode_file.write_text(f"0 {now0 - 2700}\n")

        # Tick 5 (partial rollup with smoke=SUCCESS before Tests reports): MUST NOT wipe .infra-retries!
        calls, _ = qmod._run(
            tmp_path / "t5_partial_rollup_keeps_budget",
            [qmod._pr(1, state="BLOCKED", checks=[qmod._check("smoke", "SUCCESS"), qmod._check("review", "SUCCESS")])],
            timelines={1: tl1},
            PR_QUEUE_STATE_FILE=str(state_file),
        )
        assert retries_file.read_text().strip() == f"1 {labelled_ts} 3 0"

        # Tick 6 (classifier exit 2 = retry in flight / CI grace): yields slot without burning retry or merge-retried.
        mode_file.write_text("2\n")
        calls, out = qmod._run(
            tmp_path / "t6_inprog_yields",
            [qmod._pr(1, state="BLOCKED", checks=macos_cancel), qmod._pr(2)],
            timelines={1: tl1, 2: tl2},
            PR_QUEUE_STATE_FILE=str(state_file),
        )
        assert calls == [qmod._arm(2)]
        assert "already in progress" in out

        # Tick 6b (permanent gh run rerun refusal with "cannot be rerun"): MUST count toward budget
        # instead of rolling back forever!
        retries_file.write_text("")
        mode_file.write_text("0 0\n")
        (tmp_path / "t6b_403_refusal_counts" / "gh").mkdir(exist_ok=True)
        (tmp_path / "t6b_403_refusal_counts" / "gh" / "fail_stderr").write_text(
            "run 77 cannot be rerun; workflow file is invalid (HTTP 403)\n"
        )
        calls, out = qmod._run(
            tmp_path / "t6b_403_refusal_counts",
            [qmod._pr(1, state="BLOCKED", checks=macos_cancel), qmod._pr(2)],
            timelines={1: tl1, 2: tl2},
            fail=("run rerun 77",),
            PR_QUEUE_STATE_FILE=str(state_file),
            PR_QUEUE_INFRA_RETRY_MAX="3",
            PR_QUEUE_INFRA_RETRY_BACKOFF_MIN="20",
        )
        assert calls == ["run rerun 77 --failed -R o/r", qmod._arm(2)]
        assert "counted as attempt 1 of 3" in out
        assert retries_file.read_text().strip().split()[2] == "1"

        # Tick 6c (actual "already in progress" refusal): rolls back attempt count instead of burning budget!
        retries_file.write_text("")
        (tmp_path / "t6c_already_in_progress_rollback" / "gh").mkdir(exist_ok=True)
        (tmp_path / "t6c_already_in_progress_rollback" / "gh" / "fail_stderr").write_text(
            "gh: This workflow run is already in progress (HTTP 403)\n"
        )
        calls, out = qmod._run(
            tmp_path / "t6c_already_in_progress_rollback",
            [qmod._pr(1, state="BLOCKED", checks=macos_cancel), qmod._pr(2)],
            timelines={1: tl1, 2: tl2},
            fail=("run rerun 77",),
            PR_QUEUE_STATE_FILE=str(state_file),
            PR_QUEUE_INFRA_RETRY_MAX="3",
            PR_QUEUE_INFRA_RETRY_BACKOFF_MIN="20",
        )
        assert calls == ["run rerun 77 --failed -R o/r", qmod._arm(2)]
        assert "without burning infra retry" in out
        assert retries_file.read_text().strip().split()[2] == "0"

        # Tick 7 (real macOS test FAILURE, not CANCELLED): never invokes infra lane -> normal merge-retried!
        mode_file.write_text("0 0\n")
        retries_file.write_text("")
        macos_real_fail = [
            qmod._check("smoke", "SUCCESS", run=77),
            qmod._check("macos platform tests", "FAILURE", run=77),
            qmod._check("test (3.12)", "FAILURE", run=77),
        ]
        calls, _ = qmod._run(
            tmp_path / "t7_real_macos_failure",
            [qmod._pr(1, state="BLOCKED", checks=macos_real_fail), qmod._pr(2)],
            timelines={1: tl1, 2: tl2},
            PR_QUEUE_STATE_FILE=str(state_file),
        )
        assert calls == [
            f"pr edit 1 -R o/r --add-label {qmod.RETRIED}",
            "run rerun 77 --failed -R o/r",
            qmod._arm(2),
        ]

        # Tick 8 (has merge-retried from earlier flake, now only macOS starved): recovers via infra retry!
        mode_file.write_text("0 0\n")
        retries_file.write_text("")
        calls, _ = qmod._run(
            tmp_path / "t8_retried_recovers_macos",
            [qmod._pr(1, state="BLOCKED", labels=(qmod.LABEL, qmod.RETRIED), checks=macos_cancel), qmod._pr(2)],
            timelines={1: tl1, 2: tl2},
            PR_QUEUE_STATE_FILE=str(state_file),
        )
        assert calls == ["run rerun 77 --failed -R o/r", qmod._arm(2)]

        # Tick 9 (corrupt truncated 3-column .infra-retries row): fails closed without rerunning!
        retries_file.write_text(f"1 {labelled_ts} 2\n")
        calls, out = qmod._run(
            tmp_path / "t9_corrupt_state",
            [qmod._pr(1, state="BLOCKED", checks=macos_cancel), qmod._pr(2)],
            timelines={1: tl1, 2: tl2},
            PR_QUEUE_STATE_FILE=str(state_file),
        )
        assert calls == [qmod._arm(2)]
        assert "infra retry state unreadable" in out

        # Tick 10 (PR_QUEUE_INFRA_RETRY_MAX=0): bypasses infra lane cleanly into normal merge-retried!
        retries_file.write_text("")
        calls, _ = qmod._run(
            tmp_path / "t10_max_zero",
            [qmod._pr(1, state="BLOCKED", checks=macos_cancel), qmod._pr(2)],
            timelines={1: tl1, 2: tl2},
            PR_QUEUE_STATE_FILE=str(state_file),
            PR_QUEUE_INFRA_RETRY_MAX="0",
        )
        assert calls == [
            f"pr edit 1 -R o/r --add-label {qmod.RETRIED}",
            "run rerun 77 --failed -R o/r",
            qmod._arm(2),
        ]

        # Tick 11 (Step 0 declared draft with review=FAILURE + macOS starvation): filters review out, retries macOS!
        decl_state = tmp_path / "t11_declared_with_review_fail" / "state" / "approvals"
        tl_decl = qmod._declaration(declared_min_ago=5, pushed_min_ago=20)
        calls, out = qmod._run(
            tmp_path / "t11_declared_with_review_fail",
            [qmod._declared(1, checks=[qmod._check("review", "FAILURE"), *macos_cancel])],
            timelines={1: tl_decl},
            PR_QUEUE_STATE_FILE=str(decl_state),
            PR_QUEUE_NOTIFY="1",
        )
        assert calls == ["run rerun 77 --failed -R o/r"]
        assert "started infra retry 1 of 4" in out
        assert not qmod._notices(calls)

        # Tick 12 (DRY_RUN=1): mutates neither GitHub nor .infra-retries.
        retries_file.write_text("")
        calls, _ = qmod._run(
            tmp_path / "t12_dry_run",
            [qmod._pr(1, state="BLOCKED", checks=macos_cancel)],
            timelines={1: tl1},
            PR_QUEUE_STATE_FILE=str(state_file),
            PR_QUEUE_DRY_RUN="1",
        )
        assert calls == []
        assert retries_file.read_text() == ""

        # Tick 13 (non-review checks pass): clears persisted infra retry record for PR #1.
        retries_file.write_text(f"1 {labelled_ts} 1 {now0 + 600}\n")
        calls, _ = qmod._run(
            tmp_path / "t13_clear_on_success",
            [qmod._pr(1, checks=[qmod._check("smoke"), qmod._check("macos platform tests"), qmod._check("test (3.12)")])],
            timelines={1: tl1},
            PR_QUEUE_STATE_FILE=str(state_file),
        )
        assert calls == [qmod._arm(1)]
        assert retries_file.read_text().strip() == ""

        # Tick 14 (leading-zero env value): rejected at startup with nonzero exit!
        calls, out = qmod._run(
            tmp_path / "t14_bad_octal",
            [qmod._pr(1)],
            timelines={1: tl1},
            expect_rc=1,
            PR_QUEUE_INFRA_RETRY_BACKOFF_MIN="08",
        )
        assert calls == []
        assert "no leading zero" in out
    finally:
        qmod.SCRIPT = old_script
        qmod.FAKE_GH = old_fake_gh
