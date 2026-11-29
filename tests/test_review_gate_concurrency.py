"""Concurrency, two-tier flock, and --fresh/--full tests for review_gate.py."""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "dev" / "review_gate.py"
LOCAL_SCRIPT = ROOT / "scripts" / "dev" / "review_local.py"

_spec = importlib.util.spec_from_file_location("review_gate_conc", SCRIPT)
rg = importlib.util.module_from_spec(_spec)
sys.modules["review_gate_conc"] = rg
_spec.loader.exec_module(rg)

_local_spec = importlib.util.spec_from_file_location("review_local_conc", LOCAL_SCRIPT)
rl = importlib.util.module_from_spec(_local_spec)
_local_spec.loader.exec_module(rl)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _full_rec(key: str, verdict: str = "CLEAN", findings: int = 0, disposed: bool = False,
              reviewer: str = "codex", **kwargs) -> rg.Record:
    kwargs.setdefault("head", "a" * 40)
    kwargs.setdefault("base", "b" * 40)
    kwargs.setdefault("scope", "full")
    return rg.Record(key, verdict, findings, disposed, reviewer, **kwargs)


def _app_comment(rec: rg.Record, text: str = "Reviewed implementation and callers.\nVERDICT: CLEAN",
                 url: str = "https://github.com/o/r/pull/1#issuecomment-1",
                 created_at: str = "2026-11-28T00:00:00Z") -> dict:
    app_id, actor_id = next(iter(rg.TRUSTED_REVIEW_APPS.items()))
    body = rg.render_body(rec, rec.verdict, text)
    return {
        "id": 100,
        "author_association": "NONE",
        "performed_via_github_app": {"id": app_id},
        "user": {"id": actor_id, "login": "unitares-agents[bot]", "type": "Bot"},
        "body": body,
        "html_url": url,
        "created_at": created_at,
    }


def _operator_grant(comment_id: int, head: str, key: str, after: int, now: float) -> dict:
    expires = int(now + 3600)
    return {
        "id": comment_id,
        "author_association": "OWNER",
        "user": {"login": "cirwel", "type": "User"},
        "created_at": "2026-11-28T00:00:00Z",
        "body": (
            f"<!-- {rg.CYCLE_GRANT_MARKER} head={head} key={key} after={after} expires={expires} -->\n"
            "Authorized one additional full review cycle on this revision."
        ),
    }


@pytest.fixture(autouse=True)
def _isolated_gate(monkeypatch):
    monkeypatch.delenv("UNITARES_REVIEWER", raising=False)
    monkeypatch.delenv("REVIEW_AGY_MODEL", raising=False)
    monkeypatch.setattr(rg, "_CARRY", {})
    monkeypatch.setattr(rg, "_CARRY_BASES", {})
    monkeypatch.setattr(rg, "read_native", lambda *a: rg.NativeReview([]))
    monkeypatch.setattr(rg, "native_enabled", lambda: False)
    monkeypatch.setattr(rg, "completed_review_exit", lambda repo, pr, key, head, result: result)
    monkeypatch.setattr(rg, "require_open", lambda *a: None)
    monkeypatch.setattr(rg, "require_agent_credential", lambda: None)
    monkeypatch.setattr(rg, "disabled_providers", lambda: {})
    monkeypatch.setattr(rg, "provider_cooldown", lambda *a: None)
    monkeypatch.setattr(rg, "clear_provider_cooldown", lambda *a: None)
    monkeypatch.setattr(rg, "remember_unavailable", lambda *a: None)
    monkeypatch.setattr(rg, "ROUND_CAP_ENABLED", True)
    monkeypatch.setattr(rg, "REVIEW_MIN_REASONING_CHARS", 0)
    monkeypatch.setattr(rg, "optional_cli_installed", lambda p: True)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    r = tmp_path / "repo"
    r.mkdir()
    _git(r, "init", "-q", "-b", "master")
    _git(r, "config", "user.email", "t@example.invalid")
    _git(r, "config", "user.name", "t")
    (r / "a.txt").write_text("base line\n")
    (r / "README.md").write_text("Intro.\n")
    _git(r, "add", ".")
    _git(r, "commit", "-q", "-m", "base")
    _git(r, "checkout", "-q", "-b", "gemini/feature")
    (r / "a.txt").write_text("feature change\n")
    _git(r, "commit", "-q", "-am", "feature")
    monkeypatch.chdir(r)
    return r


def test_holder_alive_and_active_family_locks_detect_per_family_locks(repo, monkeypatch):
    assert not rg.review_lock("pr-42").holder_alive()
    assert rg.active_family_locks(42) == []

    with rg.review_lock("pr-42-anthropic") as fam_lock:
        assert fam_lock.held
        fam_lock.write_meta({"head": "a" * 40, "key": "k" * 64, "family": "anthropic", "scope": "full"})
        # Coordination lock pr-42 itself is free, yet holder_alive("pr-42") sees pr-42-anthropic!
        assert rg.review_lock("pr-42").holder_alive()
        assert not rg.review_lock("pr-99").holder_alive()
        active = rg.active_family_locks(42)
        assert len(active) == 1
        assert active[0]["family"] == "anthropic"
        assert active[0]["scope"] == "full"

        # cmd_sweep skips PR #42 via holder_alive() without touching cmd_sweep.
        pr = {
            "number": 42,
            "state": "OPEN",
            "isDraft": False,
            "author": {"login": "owner"},
            "updatedAt": "2026-01-01T00:00:00Z",
            "headRefOid": "a" * 40,
            "headRefName": "gemini/feature",
            "baseRefName": "master",
            "labels": [{"name": "review-requested"}],
            "body": "",
        }
        orig_subproc_run = rg.subprocess.run
        monkeypatch.setattr(rg, "repo_slug", lambda: "owner/repo")
        monkeypatch.setattr(rg, "open_prs", lambda *a: [pr])
        monkeypatch.setattr(rg, "changed_paths", lambda *a: [])
        monkeypatch.setattr(rg, "pr_comments", lambda *a: [])
        monkeypatch.setattr(rg, "current_record", lambda *a: None)
        monkeypatch.setattr(
            rg.subprocess,
            "run",
            lambda cmd, **kw: pytest.fail("cmd_sweep overlapped active family lock")
            if cmd and cmd[0] == sys.executable else orig_subproc_run(cmd, **kw),
        )
        assert rg.cmd_sweep(SimpleNamespace(reviewer=["codex"], quiet_minutes=0, dry_run=False, worktree=str(repo))) == 0

    # Once released, pr-42-anthropic.lock is truncated to 0 bytes so active_family_locks skips it in O(1) stat()!
    assert fam_lock.path.exists()
    assert fam_lock.path.stat().st_size == 0
    real_flock = rg.fcntl.flock
    monkeypatch.setattr(rg.fcntl, "flock", lambda *a: pytest.fail("idle 0-byte family lock must not be probed with flock"))
    try:
        assert rg.active_family_locks(42) == []
    finally:
        monkeypatch.setattr(rg.fcntl, "flock", real_flock)
    assert not rg.review_lock("pr-42").holder_alive()

    # Simulated SIGKILL orphan (st_size > 0 with no live flock holder) is cleaned up & truncated to 0!
    fam_lock.path.write_text('{"family": "anthropic", "scope": "full"}')
    assert fam_lock.path.stat().st_size > 0
    assert rg.active_family_locks(42) == []
    assert fam_lock.path.stat().st_size == 0


def test_blocking_review_lock_polls_and_times_out_cleanly(repo):
    with rg.review_lock("pr-7", blocking=False) as holder:
        assert holder.held
        t0 = time.monotonic()
        with rg.review_lock("pr-7", blocking=True, timeout=0.15) as waiter:
            assert not waiter.held
        assert time.monotonic() - t0 >= 0.12

    # Releases in background thread -> blocking waiter acquires cleanly.
    ready = threading.Event()

    def hold_briefly():
        with rg.review_lock("pr-8") as lk:
            assert lk.held
            ready.set()
            time.sleep(0.15)

    t = threading.Thread(target=hold_briefly)
    t.start()
    ready.wait(timeout=2.0)
    with rg.review_lock("pr-8", blocking=True, timeout=2.0) as acquired:
        assert acquired.held
    t.join(timeout=2.0)


def test_parallel_anthropic_and_openai_run_concurrently_and_refresh_comments_on_finish(repo, monkeypatch):
    head = _git(repo, "rev-parse", "HEAD")
    base = _git(repo, "rev-parse", "master")
    key = rg.diff_key(base, head)

    comments_lock = threading.Lock()
    comments: list[dict] = []

    monkeypatch.setattr(rg, "_resolve", lambda a: (11, "o/r", key, "gemini/feature"))
    monkeypatch.setattr(rg, "changed_paths", lambda *a: ["src/oauth_provider.py"])
    monkeypatch.setattr(rg, "base_policy_paths", lambda *a: ["src/oauth_provider.py"])
    monkeypatch.setattr(rg, "pr_authors_or_unknown", lambda *a: {"google"})
    monkeypatch.setattr(rg, "waiver_reason_for", lambda *a: None)

    def read_comments(r, p):
        with comments_lock:
            return list(comments)

    def fake_post_record(pr, rec, heading, text):
        # Coordination lock pr-11 MUST be held while posting!
        with rg.review_lock("pr-11", blocking=False) as probe:
            assert not probe.held, "post_record ran outside pr-11 coordination lock"
        app_id, actor_id = next(iter(rg.TRUSTED_REVIEW_APPS.items()))
        body = rg.render_body(rec, heading, text)
        rec.text = body
        with comments_lock:
            comments.append({
                "id": len(comments) + 1,
                "author_association": "NONE",
                "performed_via_github_app": {"id": app_id},
                "user": {"id": actor_id, "login": "unitares-agents[bot]", "type": "Bot"},
                "body": body,
                "html_url": f"https://github.com/o/r/pull/11#issuecomment-{len(comments) + 1}",
                "created_at": f"2026-11-28T00:00:0{len(comments) + 1}Z",
            })

    monkeypatch.setattr(rg, "pr_comments", read_comments)
    monkeypatch.setattr(rg, "post_record", fake_post_record)

    both_in_inference = threading.Barrier(2, timeout=5.0)
    claude_posts_first = threading.Event()
    coord_free_during_inference: list[bool] = []

    def fake_run_reviewer(reviewer, prompt, out_dir, budget_s, *extra):
        # Both reviewers must reach run_reviewer simultaneously (proving true concurrency!).
        both_in_inference.wait()
        with rg.review_lock("pr-11", blocking=False) as probe:
            # At least when probed cleanly, pr-11 is NOT held across inference.
            coord_free_during_inference.append(probe.held)
        if reviewer == "claude":
            return "Reviewed auth flow thoroughly.\nVERDICT: CLEAN", "exit 0"
        # Let claude finish and post first so codex is deterministically the second finisher.
        claude_posts_first.wait(timeout=5.0)
        return "Reviewed token boundaries thoroughly.\nVERDICT: CLEAN", "exit 0"

    monkeypatch.setattr(rg, "run_reviewer", fake_run_reviewer)

    results: dict[str, int] = {}

    def run_one(provider: str):
        args = SimpleNamespace(base="master", budget=30, fresh=False, full=False, reviewer=provider)
        rc = rg.cmd_review(args)
        results[provider] = rc
        if provider == "claude":
            claude_posts_first.set()

    t1 = threading.Thread(target=run_one, args=("claude",))
    t2 = threading.Thread(target=run_one, args=("codex",))
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)

    assert any(coord_free_during_inference), "pr-11 lock should be free during inference"
    # First finisher (claude -> anthropic) sees 1 family -> NEEDS_SECOND_FAMILY (3).
    # Second finisher (codex -> openai) refreshes comments inside pr-11 lock, sees anthropic + openai -> 0!
    assert results["claude"] == rg.NEEDS_SECOND_FAMILY
    assert results["codex"] == 0
    assert rg.passing_families(comments, key) == {"anthropic", "openai"}


def test_same_family_deduplicates_while_brief_coord_lock_never_sets_joined(repo, monkeypatch):
    head = _git(repo, "rev-parse", "HEAD")
    base = _git(repo, "rev-parse", "master")
    key = rg.diff_key(base, head)

    comments_lock = threading.Lock()
    comments: list[dict] = []

    monkeypatch.setattr(rg, "_resolve", lambda a: (12, "o/r", key, "gemini/feature"))
    monkeypatch.setattr(rg, "changed_paths", lambda *a: [])
    monkeypatch.setattr(rg, "pr_comments", lambda *a: list(comments))

    def fake_post_record(pr, rec, heading, text):
        app_id, actor_id = next(iter(rg.TRUSTED_REVIEW_APPS.items()))
        body = rg.render_body(rec, heading, text)
        rec.text = body
        with comments_lock:
            comments.append({
                "id": len(comments) + 1,
                "author_association": "NONE",
                "performed_via_github_app": {"id": app_id},
                "user": {"id": actor_id, "login": "unitares-agents[bot]", "type": "Bot"},
                "body": body,
                "html_url": "https://github.com/o/r/pull/12#issuecomment-1",
                "created_at": "2026-11-28T00:00:01Z",
            })

    monkeypatch.setattr(rg, "post_record", fake_post_record)

    started = threading.Event()
    release = threading.Event()
    invocations: list[str] = []

    def fake_run_reviewer(reviewer, *a):
        invocations.append(reviewer)
        started.set()
        release.wait(timeout=5.0)
        return "Examined change.\nVERDICT: CLEAN", "exit 0"

    monkeypatch.setattr(rg, "run_reviewer", fake_run_reviewer)
    orig_sleep = time.sleep
    monkeypatch.setattr(rg.time, "sleep", lambda s: orig_sleep(min(s, 0.05)))

    out: list[int] = []

    def worker():
        out.append(rg.cmd_review(SimpleNamespace(base="master", budget=10, fresh=False, full=False, reviewer="claude")))

    t1 = threading.Thread(target=worker)
    t1.start()
    assert started.wait(timeout=3.0)

    # Start second same-family caller while first holds pr-12-anthropic.
    t2 = threading.Thread(target=worker)
    t2.start()
    orig_sleep(0.12)
    release.set()
    t1.join(timeout=5.0)
    t2.join(timeout=5.0)

    assert out == [0, 0]
    assert invocations == ["claude"], "second same-family caller must join instead of duplicating inference"

    # Also verify: waiting briefly on coordination lock pr-12 when another family posted FAILED
    # does NOT hijack codex via joined_same_family!
    comments.clear()
    failed_claude = _full_rec(key, "FAILED", 0, False, "claude", head=head, base=base)
    comments.append(_app_comment(failed_claude, text="Claude timed out"))
    invocations.clear()

    hold_ready = threading.Event()

    def brief_coord_holder():
        with rg.review_lock("pr-12") as lk:
            assert lk.held
            hold_ready.set()
            orig_sleep(0.12)

    th = threading.Thread(target=brief_coord_holder)
    th.start()
    hold_ready.wait(timeout=2.0)
    rc = rg.cmd_review(SimpleNamespace(base="master", budget=10, fresh=False, full=False, reviewer="codex"))
    th.join(timeout=2.0)
    assert rc == 0
    assert invocations == ["codex"], "brief coordination lock wait must not set joined_same_family and abort on claude's FAILED"


def test_same_family_join_waits_past_sibling_clean_and_recovers_on_unposted_exit(repo, monkeypatch):
    head = _git(repo, "rev-parse", "HEAD")
    base = _git(repo, "rev-parse", "master")
    key = rg.diff_key(base, head)

    monkeypatch.setattr(rg, "_resolve", lambda a: (13, "o/r", key, "gemini/feature"))
    monkeypatch.setattr(rg, "changed_paths", lambda *a: [])

    comments: list[dict] = []
    comments_lock = threading.Lock()
    monkeypatch.setattr(rg, "pr_comments", lambda *a: list(comments))

    def fake_post_record(pr, rec, heading, text):
        app_id, actor_id = next(iter(rg.TRUSTED_REVIEW_APPS.items()))
        body = rg.render_body(rec, heading, text)
        rec.text = body
        with comments_lock:
            comments.append({
                "id": len(comments) + 1,
                "author_association": "NONE",
                "performed_via_github_app": {"id": app_id},
                "user": {"id": actor_id, "login": "unitares-agents[bot]", "type": "Bot"},
                "body": body,
                "html_url": f"https://github.com/o/r/pull/13#issuecomment-{len(comments) + 1}",
                "created_at": "2026-11-28T00:00:01Z",
            })

    monkeypatch.setattr(rg, "post_record", fake_post_record)

    orig_sleep = time.sleep
    dup_polling = threading.Event()

    def tracked_sleep(s):
        if threading.current_thread().name == "codex-dup-thread" and s >= 1:
            dup_polling.set()
        orig_sleep(min(s, 0.04))

    monkeypatch.setattr(rg.time, "sleep", tracked_sleep)

    claude_started = threading.Event()
    codex_started = threading.Event()
    release_claude = threading.Event()
    release_codex = threading.Event()
    invocations: list[str] = []

    def fake_run_reviewer(reviewer, *a):
        invocations.append(reviewer)
        if reviewer == "claude":
            claude_started.set()
            release_claude.wait(timeout=5.0)
            return "Claude inspected diff.\nVERDICT: CLEAN", "exit 0"
        codex_started.set()
        release_codex.wait(timeout=5.0)
        return "1. [P1] Bug in src/a.txt:1\nVERDICT: FINDINGS(1)", "exit 0"

    monkeypatch.setattr(rg, "run_reviewer", fake_run_reviewer)

    results: dict[str, int] = {}
    dup_done = threading.Event()

    def run_named(label: str, provider: str):
        results[label] = rg.cmd_review(
            SimpleNamespace(base="master", budget=15, fresh=False, full=False, reviewer=provider)
        )
        if label == "codex_dup":
            dup_done.set()

    t_claude = threading.Thread(target=run_named, args=("claude", "claude"))
    t_codex = threading.Thread(target=run_named, args=("codex_1", "codex"))
    t_claude.start()
    t_codex.start()
    try:
        assert claude_started.wait(timeout=3.0)
        assert codex_started.wait(timeout=3.0)

        # Start duplicate --reviewer codex while pr-13-openai.lock is held, and wait until it enters join polling.
        t_dup = threading.Thread(target=run_named, args=("codex_dup", "codex"), name="codex-dup-thread")
        t_dup.start()
        assert dup_polling.wait(timeout=3.0)

        # Finish claude (CLEAN) while codex is STILL running!
        release_claude.set()
        t_claude.join(timeout=3.0)
        assert results["claude"] == 0
        orig_sleep(0.15)
        # Duplicate codex MUST NOT exit early on claude's CLEAN while pr-13-openai.lock is held!
        assert not dup_done.is_set(), "duplicate --reviewer codex exited early on sibling family's CLEAN!"

        # Also start a late duplicate --reviewer codex AFTER claude already posted CLEAN while codex is still running!
        t_late_dup = threading.Thread(target=run_named, args=("codex_late_dup", "codex"))
        t_late_dup.start()
        orig_sleep(0.15)
        assert "codex_late_dup" not in results

        # Now let codex finish and post FINDINGS(1).
        release_codex.set()
        t_codex.join(timeout=3.0)
        t_dup.join(timeout=3.0)
        t_late_dup.join(timeout=3.0)
    finally:
        release_claude.set()
        release_codex.set()

    assert results["codex_1"] == 1
    assert results["codex_dup"] == 1
    assert results["codex_late_dup"] == 1
    assert sorted(invocations) == ["claude", "codex"]

    # Part B: If an earlier same-family lock holder exits without posting (crash/SIGKILL
    # or brief probe collision), the waiting joiner acquires exec_lock and runs normally!
    comments.clear()
    invocations.clear()
    monkeypatch.setattr(rg, "run_reviewer", lambda r, *a: (invocations.append(r) or ("Recovered run.\nVERDICT: CLEAN", "exit 0")))

    crash_ready = threading.Event()
    release_crash = threading.Event()

    def simulated_crashed_holder():
        with rg.review_lock("pr-13-openai") as lk:
            assert lk.held
            lk.write_meta({"run_id": "dead-run", "head": head, "key": key, "family": "openai", "scope": "full"})
            crash_ready.set()
            release_crash.wait(timeout=3.0)
            # Exits without posting any GitHub comment!

    t_crash = threading.Thread(target=simulated_crashed_holder)
    t_crash.start()
    assert crash_ready.wait(timeout=2.0)

    recover_rc: list[int] = []
    t_recover = threading.Thread(
        target=lambda: recover_rc.append(
            rg.cmd_review(SimpleNamespace(base="master", budget=15, fresh=False, full=False, reviewer="codex"))
        )
    )
    t_recover.start()
    orig_sleep(0.12)
    release_crash.set()
    t_crash.join(timeout=3.0)
    t_recover.join(timeout=3.0)

    assert recover_rc == [0]
    assert invocations == ["codex"], "joiner must take over and run codex when prior holder exited without posting"


def test_third_family_blocked_atomically_at_round_cap_and_single_cycle_grant(repo, monkeypatch):
    head = _git(repo, "rev-parse", "HEAD")
    base = _git(repo, "rev-parse", "master")
    key = rg.diff_key(base, head)
    now = 1_800_000_000.0
    monkeypatch.setattr(rg.time, "time", lambda: now)

    monkeypatch.setattr(rg, "_resolve", lambda a: (15, "o/r", key, "gemini/feature"))
    monkeypatch.setattr(rg, "changed_paths", lambda *a: [])

    # Case 1: 2 prior unproductive cycles on earlier diffs -> Cycle 3 allows 2 concurrent families, blocks 3rd!
    prior_runs = [
        (now - 300, "1" * 40, [], "oldkey1", "openai"),
        (now - 200, "2" * 40, [], "oldkey2", "openai"),
    ]
    monkeypatch.setattr(rg, "pr_comments", lambda *a: [])
    monkeypatch.setattr(rg, "pr_rounds", lambda *a: rg.count_review_cycles(list(prior_runs)))

    two_running = threading.Barrier(2, timeout=5.0)
    allow_exit = threading.Event()
    ran_families: list[str] = []

    def fake_review_with_fallback(args, pr, k, reviewer):
        ran_families.append(reviewer)
        two_running.wait()
        allow_exit.wait(timeout=5.0)
        return 0

    monkeypatch.setattr(rg, "review_with_fallback", fake_review_with_fallback)

    res: dict[str, int] = {}

    def start_reviewer(provider: str, grant_id: int | None = None):
        res[provider] = rg.cmd_review(
            SimpleNamespace(base="master", budget=10, fresh=True, full=True,
                            reviewer=provider, review_cycle_grant=grant_id)
        )

    t_claude = threading.Thread(target=start_reviewer, args=("claude",))
    t_codex = threading.Thread(target=start_reviewer, args=("codex",))
    t_claude.start()
    t_codex.start()

    # Wait until both pr-15-anthropic and pr-15-openai are in-flight.
    deadline = time.monotonic() + 3.0
    while len(rg.active_family_locks(15)) < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert {m["family"] for m in rg.active_family_locks(15)} == {"anthropic", "openai"}

    # 3rd family (antigravity -> google) arriving concurrently at ROUND_CAP (3) is blocked!
    rc_third = rg.cmd_review(
        SimpleNamespace(base="master", budget=10, fresh=True, full=True, reviewer="antigravity")
    )
    assert rc_third == rg.UNREVIEWED

    allow_exit.set()
    t_claude.join(timeout=5.0)
    t_codex.join(timeout=5.0)
    assert res == {"claude": 0, "codex": 0}
    assert sorted(ran_families) == ["claude", "codex"]

    # Case 2: 3 prior unproductive cycles + a single --review-cycle-grant (after=3):
    # allows 2 concurrent families in Cycle 4, blocks 3rd family!
    prior_three = prior_runs + [(now - 100, "3" * 40, [], "oldkey3", "openai")]
    grant_comment = _operator_grant(77, head, key, after=3, now=now)
    monkeypatch.setattr(rg, "pr_comments", lambda *a: [grant_comment])
    monkeypatch.setattr(rg, "pr_rounds", lambda *a: rg.count_review_cycles(list(prior_three)))
    monkeypatch.setattr(rg, "timestamp", lambda *a: now - 10)

    ran_families.clear()
    res.clear()
    allow_exit.clear()
    two_running = threading.Barrier(2, timeout=5.0)

    t_c1 = threading.Thread(target=start_reviewer, args=("claude", 77))
    t_c2 = threading.Thread(target=start_reviewer, args=("codex", 77))
    t_c1.start()
    t_c2.start()

    deadline = time.monotonic() + 3.0
    while len(rg.active_family_locks(15)) < 2 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert {m["family"] for m in rg.active_family_locks(15)} == {"anthropic", "openai"}

    rc_grant_third = rg.cmd_review(
        SimpleNamespace(base="master", budget=10, fresh=True, full=True,
                        reviewer="antigravity", review_cycle_grant=77)
    )
    assert rc_grant_third == rg.UNREVIEWED

    allow_exit.set()
    t_c1.join(timeout=5.0)
    t_c2.join(timeout=5.0)
    assert res == {"claude": 0, "codex": 0}


def test_fresh_reruns_with_run_id_spend_third_cycle_and_block_fourth_cycle(repo, monkeypatch):
    """After 2 completed anthropic+openai cycles on (head, key), concurrent --fresh
    reruns of anthropic and openai must reserve Cycle 3 via unique run_id (not be
    deduplicated against historical (head, key, family)), blocking a 4th cycle by google!
    """
    head = _git(repo, "rev-parse", "HEAD")
    base = _git(repo, "rev-parse", "master")
    key = rg.diff_key(base, head)

    # 2 completed clean cycles of anthropic + openai on the exact same (head, key):
    comments = [
        _app_comment(_full_rec(key, "CLEAN", 0, False, "claude", head=head, base=base, review_id="hist-c1"),
                     created_at="2026-11-28T00:01:00Z"),
        _app_comment(_full_rec(key, "CLEAN", 0, False, "codex", head=head, base=base, review_id="hist-o1"),
                     created_at="2026-11-28T00:01:10Z"),
        _app_comment(_full_rec(key, "CLEAN", 0, False, "claude", head=head, base=base, review_id="hist-c2"),
                     created_at="2026-11-28T00:02:00Z"),
        _app_comment(_full_rec(key, "CLEAN", 0, False, "codex", head=head, base=base, review_id="hist-o2"),
                     created_at="2026-11-28T00:02:10Z"),
    ]

    monkeypatch.setattr(rg, "_resolve", lambda a: (16, "o/r", key, "gemini/feature"))
    monkeypatch.setattr(rg, "changed_paths", lambda *a: [])
    monkeypatch.setattr(rg, "pr_comments", lambda *a: list(comments))
    monkeypatch.setattr(rg, "read_native", lambda _r, _p, _k, _h, c: rg.NativeReview([], rounds=rg.codex_rounds(c, [], [])))

    base_rounds = rg.pr_rounds("o/r", 16, key, head, comments)
    assert base_rounds.count == 2 and base_rounds.spent == 2

    two_running = threading.Barrier(2, timeout=5.0)
    allow_exit = threading.Event()
    posted_ids: list[str] = []

    def fake_run_reviewer(reviewer, *a):
        two_running.wait()
        allow_exit.wait(timeout=5.0)
        return "Fresh full rerun.\nVERDICT: CLEAN", "exit 0"

    def fake_post_record(pr, rec, heading, text):
        posted_ids.append(rec.review_id)
        body = rg.render_body(rec, heading, text)
        rec.text = body
        comments.append(_app_comment(rec, text=text, created_at="2026-11-28T00:03:00Z"))

    monkeypatch.setattr(rg, "run_reviewer", fake_run_reviewer)
    monkeypatch.setattr(rg, "post_record", fake_post_record)

    res: dict[str, int] = {}

    def start_fresh(provider: str):
        res[provider] = rg.cmd_review(
            SimpleNamespace(base="master", budget=15, fresh=True, full=True, reviewer=provider)
        )

    t_claude = threading.Thread(target=start_fresh, args=("claude",))
    t_codex = threading.Thread(target=start_fresh, args=("codex",))
    t_claude.start()
    t_codex.start()
    try:
        deadline = time.monotonic() + 3.0
        active: list[dict] = []
        while time.monotonic() < deadline:
            active = rg.active_family_locks(16)
            if len(active) == 2 and all(m.get("run_id") for m in active):
                break
            time.sleep(0.02)
        assert {m["family"] for m in active} == {"anthropic", "openai"}
        inflight_run_ids = {m["run_id"] for m in active}
        assert len(inflight_run_ids) == 2

        # Verify inflight_budget_rounds counts the active --fresh pair as Cycle 3 (spent == 3):
        mid_rounds = rg.review_budget(rg.pr_rounds("o/r", 16, key, head, comments), 16, comments)
        mid_rounds = rg.inflight_budget_rounds(mid_rounds, 16, "google", comments)
        assert mid_rounds.count == 3 and mid_rounds.spent == 3

        # Concurrent 3rd family (google) attempting to start Cycle 4 is blocked at ROUND_CAP!
        rc_google = rg.cmd_review(
            SimpleNamespace(base="master", budget=15, fresh=True, full=True, reviewer="antigravity")
        )
        assert rc_google == rg.UNREVIEWED
    finally:
        allow_exit.set()
        t_claude.join(timeout=5.0)
        t_codex.join(timeout=5.0)

    assert res == {"claude": 0, "codex": 0}
    # Posted records reuse the exact in-flight run_id -> zero double-counting during post-to-unlock transition!
    assert set(posted_ids) == inflight_run_ids
    final_rounds = rg.review_budget(rg.pr_rounds("o/r", 16, key, head, comments), 16, comments)
    assert final_rounds.count == 3 and final_rounds.spent == 3


def test_default_followup_slims_prompt_while_fresh_and_full_force_full_scope(repo, monkeypatch):
    anchor_head = _git(repo, "rev-parse", "HEAD")
    base = _git(repo, "rev-parse", "master")
    anchor_key = rg.diff_key(base, anchor_head)

    comments = [
        _app_comment(_full_rec(anchor_key, "CLEAN", 0, False, "codex", head=anchor_head, base=base, review_id="r1"),
                     url="https://github.com/o/r/pull/20#issuecomment-1"),
        _app_comment(_full_rec(anchor_key, "CLEAN", 0, False, "claude", head=anchor_head, base=base, review_id="r2"),
                     url="https://github.com/o/r/pull/20#issuecomment-2"),
    ]

    # Commit a 1-line follow-up edit.
    (repo / "README.md").write_text("Intro.\nOne-line clarification.\n")
    _git(repo, "commit", "-qam", "1-line doc follow-up")
    head = _git(repo, "rev-parse", "HEAD")
    key = rg.diff_key(base, head)

    monkeypatch.setattr(rg, "_resolve", lambda a: (20, "o/r", key, "gemini/feature"))
    monkeypatch.setattr(rg, "changed_paths", lambda *a: ["a.txt", "README.md"])
    monkeypatch.setattr(rg, "base_policy_paths", lambda *a: ["a.txt"])
    monkeypatch.setattr(rg, "pr_authors_or_unknown", lambda *a: {"google"})
    monkeypatch.setattr(rg, "waiver_reason_for", lambda *a: None)
    monkeypatch.setattr(rg, "pr_comments", lambda *a: list(comments))

    posted: list[rg.Record] = []

    def fake_post(pr, rec, heading, text):
        body = rg.render_body(rec, heading, text)
        rec.text = body
        posted.append(rec)
        comments.append(_app_comment(rec, text=text, url=f"https://github.com/o/r/pull/20#issuecomment-{len(comments)+1}"))

    monkeypatch.setattr(rg, "post_record", fake_post)

    captured_contexts: list[str] = []

    def fake_run_reviewer(reviewer, prompt, out_dir, budget_s, materials=None, *extra):
        prior_file = out_dir / "prior-review.txt"
        captured_contexts.append(prior_file.read_text() if prior_file.exists() else "")
        return "Verified 1-line follow-up delta.\nSCOPE: FOLLOWUP\nVERDICT: CLEAN", "exit 0"

    monkeypatch.setattr(rg, "run_reviewer", fake_run_reviewer)

    # 1) Normal review.sh --reviewer codex (without --fresh or --full) runs followup_candidate (scope="fix"),
    #    retains both anchor families, and omits redundant "Original PR diff:" when conflict-free!
    rc_default = rg.cmd_review(SimpleNamespace(base="master", budget=30, fresh=False, full=False, reviewer="codex"))
    assert rc_default == 0
    assert len(posted) == 1 and posted[0].scope == "fix"
    assert rg.passing_families(comments, key) == {"openai", "anthropic"}
    assert "Current PR diff:" in captured_contexts[0]
    assert "Original PR diff:" not in captured_contexts[0]

    # 2) --fresh forces a full review pass (consistent with github-workflow-conventions.md:598)!
    captured_contexts.clear()
    monkeypatch.setattr(rg, "run_reviewer", lambda reviewer, prompt, out_dir, *a: (
        captured_contexts.append("full" if not (out_dir / "prior-review.txt").exists() else "followup")
        or ("Full review via --fresh.\nVERDICT: CLEAN", "exit 0")
    ))
    rc_fresh = rg.cmd_review(SimpleNamespace(base="master", budget=30, fresh=True, full=False, reviewer="claude"))
    assert rc_fresh == 0
    assert posted[-1].scope == "full"
    assert captured_contexts == ["full"]

    # 3) --full also forces a full review pass!
    captured_contexts.clear()
    rc_full = rg.cmd_review(SimpleNamespace(base="master", budget=30, fresh=False, full=True, reviewer="antigravity"))
    # Author family on sensitive diff returns NEEDS_SECOND_FAMILY or 0 depending on prior two families (already have openai + anthropic -> 0!).
    assert rc_full == 0
    assert posted[-1].scope == "full"

    # CLI parser accepts --full
    monkeypatch.setattr(rg, "cmd_review", lambda a: setattr(sys.modules[__name__], "_parsed_full", a.full) or 0)
    assert rg.main(["review", "--reviewer", "codex", "--full"]) == 0
    assert getattr(sys.modules[__name__], "_parsed_full") is True


def test_missing_second_family_runs_without_fresh_flag(repo, monkeypatch):
    head = _git(repo, "rev-parse", "HEAD")
    base = _git(repo, "rev-parse", "master")
    key = rg.diff_key(base, head)

    # First family (openai via codex) already passed CLEAN on a sensitive diff authored by google.
    comments = [
        _app_comment(_full_rec(key, "CLEAN", 0, False, "codex", head=head, base=base, review_id="r1")),
    ]

    monkeypatch.setattr(rg, "_resolve", lambda a: (25, "o/r", key, "gemini/feature"))
    monkeypatch.setattr(rg, "changed_paths", lambda *a: ["src/oauth_provider.py"])
    monkeypatch.setattr(rg, "base_policy_paths", lambda *a: ["src/oauth_provider.py"])
    monkeypatch.setattr(rg, "pr_authors_or_unknown", lambda *a: {"google"})
    monkeypatch.setattr(rg, "waiver_reason_for", lambda *a: None)
    monkeypatch.setattr(rg, "pr_comments", lambda *a: list(comments))

    ran: list[str] = []

    def fake_review_with_fallback(args, pr, k, reviewer):
        ran.append(reviewer)
        rec = _full_rec(key, "CLEAN", 0, False, reviewer, head=head, base=base, review_id="r2")
        comments.append(_app_comment(rec, url="https://github.com/o/r/pull/25#issuecomment-2"))
        args.completed_by = reviewer
        return 0

    monkeypatch.setattr(rg, "review_with_fallback", fake_review_with_fallback)

    # Same already-passing family (codex) without --fresh does NOT re-run; returns NEEDS_SECOND_FAMILY.
    assert rg.cmd_review(SimpleNamespace(base="master", budget=30, fresh=False, full=False, reviewer="codex")) == rg.NEEDS_SECOND_FAMILY
    assert ran == []

    # Author family (antigravity -> google) without --fresh does NOT clear existing.
    assert rg.cmd_review(SimpleNamespace(base="master", budget=30, fresh=False, full=False, reviewer="antigravity")) == rg.NEEDS_SECOND_FAMILY
    assert ran == []

    # Missing eligible second family (claude -> anthropic) WITHOUT --fresh runs and completes 2-family coverage!
    assert rg.cmd_review(SimpleNamespace(base="master", budget=30, fresh=False, full=False, reviewer="claude")) == 0
    assert ran == ["claude"]


def test_review_local_releases_pr_lock_during_ollama_inference(repo, monkeypatch):
    head = _git(repo, "rev-parse", "HEAD")
    base = _git(repo, "rev-parse", "master")

    monkeypatch.setattr(rl, "gate_module", lambda: rg)
    monkeypatch.setattr(rl, "pr_info", lambda *a: {"state": "OPEN", "headRefOid": head, "baseRefOid": base})
    monkeypatch.setattr(rl, "api", lambda *a: {
        "details": {"format": "gguf"},
        "capabilities": ["tools"],
        "model_info": {"general.architecture": "gemma4", "gemma4.context_length": 131072},
    })
    monkeypatch.setattr(rg, "repo_slug", lambda: "o/r")
    monkeypatch.setattr(rg, "pr_comments", lambda *a: [])
    monkeypatch.setattr(rg, "pr_rounds", lambda *a: rg.CodexRounds())

    orig_cmd = rl.command

    def check_fetch_outside_lock(*a, **kw):
        if a[:2] == ("git", "fetch"):
            with rg.review_lock("pr-31", blocking=False) as fetch_probe:
                assert fetch_probe.held, "git fetch must not hold pr-31 coordination lock"
            return ""
        return orig_cmd(*a, **kw)

    monkeypatch.setattr(rl, "command", check_fetch_outside_lock)
    monkeypatch.setattr(Path, "home", lambda: repo)

    seen_locks: dict[str, object] = {}
    cache_dir = repo / ".git" / "local-reviews"

    def fake_ollama_review(*a, **kw):
        with rg.review_lock("pr-31", blocking=False) as coord_probe:
            seen_locks["coord_free"] = coord_probe.held
        with rg.review_lock("pr-31-google", blocking=False) as fam_probe:
            seen_locks["family_held"] = not fam_probe.held
        # Mid-flight staging dir is dot-prefixed (.in-progress-pr-31-...), so concurrent
        # review_gate.py calls to local_completed_rounds / review_budget succeed cleanly!
        entries = [p.name for p in cache_dir.iterdir()]
        seen_locks["midflight_entries"] = entries
        seen_locks["midflight_completed_rounds"] = rg.local_completed_rounds(cache_dir, 31, set())
        seen_locks["midflight_budget_count"] = rg.review_budget(rg.CodexRounds(), 31, []).count
        return "Inspected changed files and callers.\nVERDICT: CLEAN", [], {}

    monkeypatch.setattr(rl, "review", fake_ollama_review)
    posted: list[rg.Record] = []
    monkeypatch.setattr(rg, "post_record", lambda pr, rec, *a: posted.append(rec))

    assert rl.cli(["--repo", str(repo), "--pr", "31", "--model", "gemma4", "--record"]) == 0
    assert seen_locks["coord_free"] is True
    assert seen_locks["family_held"] is True
    mid_entries = seen_locks["midflight_entries"]
    assert isinstance(mid_entries, list) and len(mid_entries) == 1
    assert mid_entries[0].startswith(".in-progress-pr-31-")
    assert seen_locks["midflight_completed_rounds"] == 0
    assert seen_locks["midflight_budget_count"] == 0
    # After completion, staging dir is atomically replaced by pr-31-* with manifest.json!
    final_entries = list(cache_dir.iterdir())
    assert len(final_entries) == 1 and final_entries[0].name.startswith("pr-31-")
    assert (final_entries[0] / "manifest.json").is_file()
    assert len(posted) == 1 and posted[0].reviewer == "gemma-local"


def test_post_inference_lock_timeout_still_publishes_completed_review(repo, monkeypatch, capsys):
    head = _git(repo, "rev-parse", "HEAD")
    base = _git(repo, "rev-parse", "master")
    key = rg.diff_key(base, head)

    monkeypatch.setattr(rg, "POST_LOCK_TIMEOUT_S", 0.05)
    monkeypatch.setattr(rg, "run_reviewer", lambda *a: ("Completed expensive review.\nVERDICT: CLEAN", "exit 0"))
    posted: list[rg.Record] = []
    monkeypatch.setattr(rg, "post_record", lambda pr, rec, *a: posted.append(rec))

    # Hold pr-55 coordination lock past POST_LOCK_TIMEOUT_S; completed review MUST still post!
    with rg.review_lock("pr-55") as stuck:
        assert stuck.held
        rc = rg._review_locked(SimpleNamespace(base="master", budget=30, _keep_pub_lock=True), 55, key, "claude")
    err = capsys.readouterr().err
    assert rc == 0
    assert len(posted) == 1 and posted[0].verdict == "CLEAN"
    assert "posting completed review record anyway" in err


def test_unclassified_inflight_local_run_spends_cycle_and_blocks_fourth_cycle(repo, monkeypatch):
    head = _git(repo, "rev-parse", "HEAD")
    base = _git(repo, "rev-parse", "master")
    key = rg.diff_key(base, head)

    comments = [
        _app_comment(_full_rec(key, "CLEAN", 0, False, "claude", head=head, base=base, review_id="u-c1"),
                     created_at="2026-11-28T00:01:00Z"),
        _app_comment(_full_rec(key, "CLEAN", 0, False, "codex", head=head, base=base, review_id="u-o1"),
                     created_at="2026-11-28T00:01:10Z"),
        _app_comment(_full_rec(key, "CLEAN", 0, False, "claude", head=head, base=base, review_id="u-c2"),
                     created_at="2026-11-28T00:02:00Z"),
        _app_comment(_full_rec(key, "CLEAN", 0, False, "codex", head=head, base=base, review_id="u-o2"),
                     created_at="2026-11-28T00:02:10Z"),
    ]
    monkeypatch.setattr(rg, "_resolve", lambda a: (17, "o/r", key, "gemini/feature"))
    monkeypatch.setattr(rg, "changed_paths", lambda *a: [])
    monkeypatch.setattr(rg, "pr_comments", lambda *a: list(comments))
    monkeypatch.setattr(rg, "read_native", lambda _r, _p, _k, _h, c: rg.NativeReview([], rounds=rg.codex_rounds(c, [], [])))

    # Hold an unclassified local review lock (e.g. ollama:qwen -> family=None on pr-17-local.lock):
    with rg.review_lock("pr-17-local") as qwen_lock:
        assert qwen_lock.held
        qwen_lock.write_meta({
            "run_id": "qwen-run-1",
            "head": head,
            "key": key,
            "family": None,
            "reviewer": "qwen2-local",
            "scope": "full",
            "started_at": 1_800_000_000.0,
        })
        rounds = rg.review_budget(rg.pr_rounds("o/r", 17, key, head, comments), 17, comments)
        rounds = rg.inflight_budget_rounds(rounds, 17, "anthropic", comments)
        assert rounds.count == 3 and rounds.spent == 3

        # Concurrent claude (--fresh) attempting to open a 4th cycle without authorization is blocked!
        rc = rg.cmd_review(
            SimpleNamespace(base="master", budget=10, fresh=True, full=True, reviewer="claude")
        )
        assert rc == rg.UNREVIEWED


def test_same_family_join_matches_native_and_capped_records_without_rerunning(repo, monkeypatch):
    anchor_head = _git(repo, "rev-parse", "HEAD")
    base = _git(repo, "rev-parse", "master")
    anchor_key = rg.diff_key(base, anchor_head)

    (repo / "a.txt").write_text("feature change fixed\n")
    _git(repo, "commit", "-qam", "fix finding")
    head = _git(repo, "rev-parse", "HEAD")
    key = rg.diff_key(base, head)

    monkeypatch.setattr(rg, "_resolve", lambda a: (18, "o/r", key, "gemini/feature"))
    monkeypatch.setattr(rg, "changed_paths", lambda *a: [])
    orig_sleep = time.sleep
    join_waiting = threading.Event()

    def tracked_sleep(s):
        if s >= 1:
            join_waiting.set()
        orig_sleep(min(s, 0.04))

    monkeypatch.setattr(rg.time, "sleep", tracked_sleep)
    monkeypatch.setattr(rg, "run_reviewer", lambda *a: pytest.fail("joiner must not start duplicate reviewer"))

    # Part A: Active openai lock completes via codex-native (whose Record carries no review_id == joined_run_id):
    comments: list[dict] = []
    native_recs: list[rg.Record] = []
    monkeypatch.setattr(rg, "pr_comments", lambda *a: list(comments))
    monkeypatch.setattr(rg, "read_native", lambda *a: rg.NativeReview(list(native_recs)))
    monkeypatch.setattr(rg, "post_record", lambda *a: None)

    nat_ready = threading.Event()
    nat_release = threading.Event()

    def native_holder():
        with rg.review_lock("pr-18-openai") as lk:
            assert lk.held
            lk.write_meta({"run_id": "nat-holder-1", "head": head, "key": key, "family": "openai", "scope": "full"})
            nat_ready.set()
            nat_release.wait(timeout=5.0)
            native_recs.append(rg.Record(key, "CLEAN", 0, False, "codex-native", head=head, scope="full"))

    th = threading.Thread(target=native_holder)
    th.start()
    assert nat_ready.wait(timeout=2.0)

    join_waiting.clear()
    nat_out: list[int] = []
    t_join = threading.Thread(
        target=lambda: nat_out.append(
            rg.cmd_review(SimpleNamespace(base="master", budget=10, fresh=False, full=False, reviewer="codex"))
        )
    )
    t_join.start()
    assert join_waiting.wait(timeout=5.0)
    nat_release.set()
    th.join(timeout=3.0)
    t_join.join(timeout=3.0)
    assert nat_out == [0]

    # Part B: Active lock completes via capped_review (fix-verify:<verifier>, stamped with args._review_run_id):
    native_recs.clear()
    comments.append(
        _app_comment(
            _full_rec(anchor_key, "FINDINGS", 1, False, "codex", head=anchor_head, base=base, review_id="prior-full"),
            text="1. [P2] Minor note in a.txt:1\nVERDICT: FINDINGS(1)",
        )
    )
    cap_ready = threading.Event()
    cap_release = threading.Event()

    def capped_holder():
        with rg.review_lock("pr-18-openai") as lk:
            assert lk.held
            lk.write_meta({"run_id": "cap-holder-1", "head": head, "key": key, "family": "openai", "scope": "fix"})
            cap_ready.set()
            cap_release.wait(timeout=5.0)
            rec = rg.Record(key, "CLEAN", 0, False, "fix-verify:ollama:gemma4:latest")
            rg.stamp_record(
                rec, base, "fix", "Targeted follow-up.\nVERDICT: CLEAN",
                SimpleNamespace(review_id="cap-holder-1", reviewed_from=anchor_head, fixes_only=True),
                head=head, base_oid=base,
            )
            comments.append(_app_comment(rec, text="Targeted follow-up.\nVERDICT: CLEAN"))

    th_cap = threading.Thread(target=capped_holder)
    th_cap.start()
    assert cap_ready.wait(timeout=2.0)

    join_waiting.clear()
    cap_out: list[int] = []
    t_join_cap = threading.Thread(
        target=lambda: cap_out.append(
            rg.cmd_review(SimpleNamespace(base="master", budget=10, fresh=False, full=False, reviewer="codex"))
        )
    )
    t_join_cap.start()
    assert join_waiting.wait(timeout=5.0)
    cap_release.set()
    th_cap.join(timeout=3.0)
    t_join_cap.join(timeout=3.0)
    assert cap_out == [0]

    # Part C: Native FINDINGS becoming visible right after initial current_record() while
    # family lock is still held is never captured into pre_join_native or discarded on join.
    comments.clear()
    native_recs.clear()
    race_ready = threading.Event()
    race_release = threading.Event()

    orig_current_record = rg.current_record

    def flip_after_current_record(repo_arg, pr_arg, key_arg, head_arg, comments_arg, native_records=None):
        res = orig_current_record(repo_arg, pr_arg, key_arg, head_arg, comments_arg, native_records)
        if not native_recs:
            native_recs.append(rg.Record(key, "FINDINGS", 1, False, "codex-native", head=head, scope="full"))
        return res

    monkeypatch.setattr(rg, "current_record", flip_after_current_record)

    def native_findings_holder():
        with rg.review_lock("pr-18-openai") as lk:
            assert lk.held
            lk.write_meta({"run_id": "nat-findings-holder", "head": head, "key": key, "family": "openai", "scope": "full"})
            race_ready.set()
            race_release.wait(timeout=5.0)

    th_race = threading.Thread(target=native_findings_holder)
    th_race.start()
    assert race_ready.wait(timeout=2.0)

    join_waiting.clear()
    race_out: list[int] = []
    t_join_race = threading.Thread(
        target=lambda: race_out.append(
            rg.cmd_review(SimpleNamespace(base="master", budget=10, fresh=True, full=False, reviewer="codex"))
        )
    )
    t_join_race.start()
    assert join_waiting.wait(timeout=5.0)
    race_release.set()
    th_race.join(timeout=3.0)
    t_join_race.join(timeout=3.0)
    assert race_out == [1]


