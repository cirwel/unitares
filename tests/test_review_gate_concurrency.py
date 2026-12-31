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


def _envelope(reviewer, answer):
    if reviewer == "antigravity":
        return json.dumps({"status": "SUCCESS", "response": answer})
    if reviewer == "claude":
        model = "claude-fable-5-2"
        return json.dumps({"type": "result", "subtype": "success", "is_error": False,
                           "terminal_reason": "completed", "stop_reason": "end_turn", "result": answer,
                           "modelUsage": {model: {"canonicalModel": model, "outputTokens": 20, "provider": "firstParty"}}})
    return answer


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
            return _envelope(reviewer, "Reviewed auth flow thoroughly.\nVERDICT: CLEAN"), "exit 0"
        # Let claude finish and post first so codex is deterministically the second finisher.
        claude_posts_first.wait(timeout=5.0)
        return _envelope(reviewer, "Reviewed token boundaries thoroughly.\nVERDICT: CLEAN"), "exit 0"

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
        return _envelope(reviewer, "Examined change.\nVERDICT: CLEAN"), "exit 0"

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
            return _envelope(reviewer, "Claude inspected diff.\nVERDICT: CLEAN"), "exit 0"
        codex_started.set()
        release_codex.wait(timeout=5.0)
        return _envelope(reviewer, "1. [P1] Bug in src/a.txt:1\nVERDICT: FINDINGS(1)"), "exit 0"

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
    monkeypatch.setattr(rg, "run_reviewer", lambda r, *a: (invocations.append(r) or (_envelope(r, "Recovered run.\nVERDICT: CLEAN"), "exit 0")))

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

    def check_concurrent_pair(grant_id: int | None = None):
        # A family lock exists before its reservation metadata is published.
        # Join both reviewers at inference before inspecting those locks.
        running = threading.Barrier(3, timeout=15.0)
        allow_exit = threading.Event()
        ran_families: list[str] = []
        res: dict[str, int] = {}

        def fake_review_with_fallback(args, pr, k, reviewer):
            ran_families.append(reviewer)
            running.wait()
            assert allow_exit.wait(timeout=15.0)
            return 0

        monkeypatch.setattr(rg, "review_with_fallback", fake_review_with_fallback)

        def start_reviewer(provider: str):
            res[provider] = rg.cmd_review(
                SimpleNamespace(base="master", budget=10, fresh=True, full=True,
                                reviewer=provider, review_cycle_grant=grant_id)
            )

        workers = [threading.Thread(target=start_reviewer, args=(name,)) for name in ("claude", "codex")]
        for worker in workers:
            worker.start()
        try:
            running.wait()
            active = rg.active_family_locks(15)
            assert {m["family"] for m in active} == {"anthropic", "openai"}
            assert all(m.get("run_id") for m in active)
            rc_third = rg.cmd_review(
                SimpleNamespace(base="master", budget=10, fresh=True, full=True,
                                reviewer="antigravity", review_cycle_grant=grant_id)
            )
            assert rc_third == rg.UNREVIEWED
        finally:
            allow_exit.set()
            for worker in workers:
                worker.join(timeout=15.0)
        assert res == {"claude": 0, "codex": 0}
        assert sorted(ran_families) == ["claude", "codex"]

    check_concurrent_pair()

    # Case 2: 3 prior unproductive cycles + a single --review-cycle-grant (after=3):
    # allows 2 concurrent families in Cycle 4, blocks 3rd family!
    prior_three = prior_runs + [(now - 100, "3" * 40, [], "oldkey3", "openai")]
    grant_comment = _operator_grant(77, head, key, after=3, now=now)
    monkeypatch.setattr(rg, "pr_comments", lambda *a: [grant_comment])
    monkeypatch.setattr(rg, "pr_rounds", lambda *a: rg.count_review_cycles(list(prior_three)))
    monkeypatch.setattr(rg, "timestamp", lambda *a: now - 10)

    check_concurrent_pair(77)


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

    two_running = threading.Barrier(2, timeout=15.0)
    allow_exit = threading.Event()
    posted_ids: list[str] = []

    def fake_run_reviewer(reviewer, *a):
        two_running.wait()
        allow_exit.wait(timeout=15.0)
        return _envelope(reviewer, "Fresh full rerun.\nVERDICT: CLEAN"), "exit 0"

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
        deadline = time.monotonic() + 15.0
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
        t_claude.join(timeout=15.0)
        t_codex.join(timeout=15.0)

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
        return _envelope(reviewer, "Verified 1-line follow-up delta.\nSCOPE: FOLLOWUP\nVERDICT: CLEAN"), "exit 0"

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
    def full_review(reviewer, prompt, out_dir, *args, retry_agy_default=False):
        assert retry_agy_default == (reviewer == "antigravity")
        if reviewer == "antigravity":
            (out_dir / "agy-model.txt").write_text(rg.agy_model_name())
        captured_contexts.append("full" if not (out_dir / "prior-review.txt").exists() else "followup")
        return _envelope(reviewer, "Full review via an explicit request.\nVERDICT: CLEAN"), "exit 0"

    monkeypatch.setattr(rg, "run_reviewer", full_review)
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


@pytest.mark.parametrize("architecture, reviewer, lineage, hosted", [
    ("gemma4", "gemma-local", "google", "gemini"),
    ("gptoss", "openai-local", "openai", "codex"),
    ("qwen2", "qwen-local", None, "gemini"),
])
def test_review_local_releases_pr_lock_during_ollama_inference(
        repo, monkeypatch, architecture, reviewer, lineage, hosted):
    head = _git(repo, "rev-parse", "HEAD")
    base = _git(repo, "rev-parse", "master")

    monkeypatch.setattr(rl, "gate_module", lambda: rg)
    monkeypatch.setattr(rl, "pr_info", lambda *a: {
        "state": "OPEN", "headRefOid": head, "baseRefOid": base, "baseRefName": "master"})
    monkeypatch.setattr(rl, "api", lambda *a: {
        "details": {"format": "gguf"},
        "capabilities": ["tools"],
        "model_info": {"general.architecture": architecture, f"{architecture}.context_length": 131072},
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
    key = rg.diff_key(base, head)
    hosted_family = rg.provider_family(hosted)
    first = _app_comment(_full_rec(key, reviewer="claude", head=head, base=base, review_id="hosted"))
    prior = rg.codex_rounds([first], [], [])

    def fake_ollama_review(*a, **kw):
        with rg.review_lock("pr-31", blocking=False) as coord_probe:
            seen_locks["coord_free"] = coord_probe.held
        with rg.review_lock("pr-31-local", blocking=False) as local_probe:
            seen_locks["local_held"] = not local_probe.held
        with rg.review_lock(f"pr-31-{hosted_family}", blocking=False) as fam_probe:
            seen_locks["hosted_free"] = fam_probe.held
        [meta] = rg.active_family_locks(31)
        assert meta["family"] is None
        assert not rg._lock_matches_reviewer(meta, hosted, hosted_family)
        seen_locks["reserved"] = rg.inflight_budget_rounds(prior, 31, hosted_family)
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

    assert rl.cli(["--repo", str(repo), "--pr", "31", "--model", "custom-alias", "--record"]) == 0
    assert seen_locks["coord_free"] is True
    assert seen_locks["local_held"] is True
    assert seen_locks["hosted_free"] is True
    mid_entries = seen_locks["midflight_entries"]
    assert isinstance(mid_entries, list) and len(mid_entries) == 1
    assert mid_entries[0].startswith(".in-progress-pr-31-")
    assert seen_locks["midflight_completed_rounds"] == 0
    assert seen_locks["midflight_budget_count"] == 0
    # After completion, staging dir is atomically replaced by pr-31-* with manifest.json!
    final_entries = list(cache_dir.iterdir())
    assert len(final_entries) == 1 and final_entries[0].name.startswith("pr-31-")
    assert (final_entries[0] / "manifest.json").is_file()
    assert len(posted) == 1 and posted[0].reviewer == reviewer
    assert rg.record_family(posted[0]) is None
    cached = rg.review_budget(prior, 31, [first])
    comments = [first, _app_comment(posted[0])]
    published = rg.review_budget(rg.codex_rounds(comments, [], []), 31, comments)
    for ledger in (seen_locks["reserved"], cached, published):
        assert ledger.count == (1 if lineage else 2)
        assert ledger.cycles[-1].families == ({"anthropic", lineage} if lineage else {None})
    assert rg.passing_families(comments, key) == {"anthropic"}


def test_post_inference_lock_timeout_still_publishes_completed_review(repo, monkeypatch, capsys):
    head = _git(repo, "rev-parse", "HEAD")
    base = _git(repo, "rev-parse", "master")
    key = rg.diff_key(base, head)

    monkeypatch.setattr(rg, "POST_LOCK_TIMEOUT_S", 0.05)
    monkeypatch.setattr(rg, "run_reviewer", lambda *a: (_envelope(a[0], "Completed expensive review.\nVERDICT: CLEAN"), "exit 0"))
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

        # Another unclassified caller (exclude_family=None) also sees the active unclassified run!
        rounds_unclass = rg.review_budget(rg.pr_rounds("o/r", 17, key, head, comments), 17, comments)
        rounds_unclass = rg.inflight_budget_rounds(rounds_unclass, 17, None, comments)
        assert rounds_unclass.count == 3 and rounds_unclass.spent == 3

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


@pytest.mark.parametrize("branch,body", [
    ("claude/fix", ""),
    ("agy/fix", "Model: claude-opus-5-5\nUNITARES agent: 9203c516-50c5-4ce1-aec5-765a030f0fda"),
])
def test_second_family_runs_over_open_findings_without_hiding_them_and_labels_skips(
        repo, monkeypatch, capsys, branch, body):
    head = _git(repo, "rev-parse", "HEAD")
    base = _git(repo, "rev-parse", "master")
    key = rg.diff_key(base, head)

    codex_finding = _full_rec(key, "FINDINGS", 1, False, "codex", head=head, base=base, review_id="r-codex")
    comments = [
        _app_comment(
            codex_finding,
            text="[P1] a.txt:1 unhandled pause receipt.\nVERDICT: FINDINGS(1)",
            url="https://github.com/o/r/pull/60#issuecomment-1",
            created_at="2026-11-28T00:00:01Z",
        ),
    ]

    monkeypatch.setattr(rg, "_resolve", lambda a: (60, "o/r", key, branch))
    monkeypatch.setattr(rg, "changed_paths", lambda *a: ["a.txt"])
    monkeypatch.setattr(rg, "base_policy_paths", lambda *a: [])
    # This local repo has no origin. Ordinary review still knows the signed
    # author when the branch prefix names no family.
    monkeypatch.setattr(rg, "gh_json", lambda *a: {
        "body": body, "head": {"sha": head, "ref": branch}, "base": {"ref": "master", "sha": base},
    })
    monkeypatch.setattr(rg, "pr_comments", lambda *a: list(comments))

    ran: list[str] = []
    next_outcome: dict[str, tuple[str, int, int]] = {}

    def fake_review_with_fallback(args, pr, k, reviewer):
        ran.append(reviewer)
        verdict, count, rc = next_outcome[reviewer]
        if verdict != "FAILED":
            rec = _full_rec(
                key, verdict, count, False, reviewer,
                model="gemini-4-neon-high" if reviewer == "antigravity" else "",
                head=head, base=base, review_id=f"r-{reviewer}-{len(comments)}",
            )
            comments.append(
                _app_comment(
                    rec,
                    text=f"[P2] a.txt:1 issue.\nVERDICT: FINDINGS({count})" if count else "All good.\nVERDICT: CLEAN",
                    url=f"https://github.com/o/r/pull/60#issuecomment-{len(comments) + 1}",
                    created_at=f"2026-11-28T00:00:0{len(comments) + 1}Z",
                )
            )
            args.completed_by = reviewer
        return rc

    monkeypatch.setattr(rg, "review_with_fallback", fake_review_with_fallback)

    # 1) Same family (codex) with or without --fresh NEVER rerolls open findings and prints NOT RUN.
    for fresh in (False, True):
        rc_same = rg.cmd_review(SimpleNamespace(base="master", budget=30, fresh=fresh, full=False, reviewer="codex"))
        out_same = capsys.readouterr().out
        assert rc_same == 1
        assert ran == []
        assert "NOT RUN: --reviewer codex skipped" in out_same
        assert "unresolved findings must be fixed or disposed" in out_same

    # 2) PR author family (Anthropic) is skipped with explicit NOT RUN banner.
    rc_author = rg.cmd_review(SimpleNamespace(base="master", budget=30, fresh=False, full=False, reviewer="claude"))
    out_author = capsys.readouterr().out
    assert rc_author == 1
    assert ran == []
    assert "NOT RUN: --reviewer claude skipped" in out_author
    assert "anthropic is a PR author family" in out_author

    # 3) If the unrun second family (antigravity -> google) fails (UNREVIEWED = 2), preserve exit 2
    #    rather than masquerading codex's open finding as an antigravity exit-1 review!
    next_outcome["antigravity"] = ("FAILED", 0, rg.UNREVIEWED)
    rc_fail = rg.cmd_review(SimpleNamespace(base="master", budget=30, fresh=False, full=False, reviewer="antigravity"))
    out_fail = capsys.readouterr().out
    assert rc_fail == rg.UNREVIEWED
    assert ran == ["antigravity"]
    assert "antigravity did not complete (UNREVIEWED)" in out_fail

    # 4) Eligible unrun second family (antigravity -> google) runs over codex's open FINDINGS:
    #    when antigravity is CLEAN, google is recorded while codex's finding stays open (exit 1)!
    ran.clear()
    next_outcome["antigravity"] = ("CLEAN", 0, 0)
    rc_clean_second = rg.cmd_review(SimpleNamespace(base="master", budget=30, fresh=False, full=False, reviewer="antigravity"))
    out_clean_second = capsys.readouterr().out
    assert rc_clean_second == 1
    assert ran == ["antigravity"]
    assert "antigravity review completed; open findings from codex still need fixes or dispositions" in out_clean_second
    assert rg.passing_families(comments, key) == {"google"}
    assert rg.latest_matching(comments, key).reviewer == "codex"

    # 5) Calling antigravity again now that google already reviewed this key skips with NOT RUN.
    ran.clear()
    rc_repeat = rg.cmd_review(SimpleNamespace(base="master", budget=30, fresh=False, full=False, reviewer="antigravity"))
    out_repeat = capsys.readouterr().out
    assert rc_repeat == 1
    assert ran == []
    assert "NOT RUN: --reviewer antigravity skipped" in out_repeat


def test_second_family_runs_full_pass_after_non_sensitive_followup_without_fresh(repo, monkeypatch, capsys):
    anchor_head = _git(repo, "rev-parse", "HEAD")
    base = _git(repo, "rev-parse", "master")
    anchor_key = rg.diff_key(base, anchor_head)

    # Commit 1: codex (openai) full review had a minor [P2] finding.
    comments = [
        _app_comment(
            _full_rec(anchor_key, "FINDINGS", 1, False, "codex", head=anchor_head, base=base, review_id="r1"),
            text="[P2] README.md:1 clarify wording.\nVERDICT: FINDINGS(1)",
            url="https://github.com/o/r/pull/61#issuecomment-1",
            created_at="2026-11-28T00:00:01Z",
        ),
    ]

    # Commit 2: author fixes the [P2], and codex posts a CLEAN scope="fix" follow-up.
    (repo / "README.md").write_text("Intro.\nClarified wording.\n")
    _git(repo, "commit", "-qam", "fix p2")
    head = _git(repo, "rev-parse", "HEAD")
    key = rg.diff_key(base, head)

    # First verify: if an earlier attempt on Commit 2 merely posted FAILED (before any CLEAN),
    # retrying on a non-sensitive diff STILL uses scope="fix" follow-up (never forced into full!).
    failed_only = comments + [
        _app_comment(
            _full_rec(key, "FAILED", 0, False, "codex", head=head, base=base, review_id="r-fail-first"),
            text="Transient provider failure",
            url="https://github.com/o/r/pull/61#issuecomment-99",
            created_at="2026-11-28T00:00:01Z",
        )
    ]

    fix_rec = rg.Record(
        key, "CLEAN", 0, False, "codex",
        head=head, base=base, scope="fix", review_id="r2",
        from_head=anchor_head, from_key=anchor_key,
    )
    comments.append(
        _app_comment(
            fix_rec,
            text="Verified fix.\nSCOPE: FOLLOWUP\nVERDICT: CLEAN",
            url="https://github.com/o/r/pull/61#issuecomment-2",
            created_at="2026-11-28T00:00:02Z",
        )
    )

    monkeypatch.setattr(rg, "_resolve", lambda a: (61, "o/r", key, "claude/sync-state-receipt-mode"))
    monkeypatch.setattr(rg, "changed_paths", lambda *a: ["a.txt", "README.md"])
    monkeypatch.setattr(rg, "base_policy_paths", lambda *a: [])
    monkeypatch.setattr(rg, "pr_authors_or_unknown", lambda *a: {"anthropic"})

    seen_scopes: list[tuple[str, str]] = []

    def fake_review_with_fallback(args, pr, k, reviewer):
        followup = getattr(args, "followup", None)
        seen_scopes.append((reviewer, "fix" if followup else "full"))
        rec = _full_rec(
            key, "FINDINGS", 2, False, reviewer,
            model="gemini-4-neon-high" if reviewer == "antigravity" else "",
            head=head, base=base, review_id="r3",
        )
        comments.append(
            _app_comment(
                rec,
                text="[P2] a.txt:1 first.\n[P2] README.md:2 second.\nVERDICT: FINDINGS(2)",
                url="https://github.com/o/r/pull/61#issuecomment-3",
                created_at="2026-11-28T00:00:03Z",
            )
        )
        return 1

    monkeypatch.setattr(rg, "pr_comments", lambda *a: list(failed_only))
    monkeypatch.setattr(rg, "review_with_fallback", lambda args, pr, k, reviewer: (
        seen_scopes.append((reviewer, "fix" if getattr(args, "followup", None) else "full")) or 0
    ))
    assert rg.cmd_review(SimpleNamespace(base="master", budget=30, fresh=False, full=False, reviewer="antigravity")) == 0
    assert seen_scopes == [("antigravity", "fix")], "FAILED record on current diff must not force retry into a full cycle"
    seen_scopes.clear()
    capsys.readouterr()

    monkeypatch.setattr(rg, "pr_comments", lambda *a: list(comments))
    monkeypatch.setattr(rg, "review_with_fallback", fake_review_with_fallback)
    monkeypatch.setattr(rg, "capped_review", lambda *a: pytest.fail("must not divert second family into capped_review"))

    # Same family (codex) without --fresh skips cleanly with NOT RUN banner.
    assert rg.cmd_review(SimpleNamespace(base="master", budget=30, fresh=False, full=False, reviewer="codex")) == 0
    assert "NOT RUN: --reviewer codex skipped" in capsys.readouterr().out
    assert seen_scopes == []

    # Second family (antigravity -> google) WITHOUT --fresh skips follow-up and runs a FULL pass!
    assert rg.cmd_review(SimpleNamespace(base="master", budget=30, fresh=False, full=False, reviewer="antigravity")) == 1
    out = capsys.readouterr().out
    assert "skipping follow-up: google has no full-review anchor on this diff; running full pass" in out
    assert seen_scopes == [("antigravity", "full")]

    # Preflight mode validates reviewer selection without launching any model.
    assert rg.cmd_review(SimpleNamespace(base="master", budget=30, fresh=False, full=False, reviewer="codex", preflight=True)) == 0
    assert rg.cmd_review(SimpleNamespace(base="master", budget=30, fresh=False, full=False, reviewer=None, preflight=True)) == rg.UNREVIEWED


def test_review_sh_background_token_guard_sync_preflight_and_unique_logs(tmp_path):
    import os
    import shutil

    proj = tmp_path / "proj"
    dev_dir = proj / "scripts" / "dev"
    dev_dir.mkdir(parents=True)
    review_sh = dev_dir / "review.sh"
    shutil.copy2(ROOT / "scripts" / "dev" / "review.sh", review_sh)

    stub_gate = dev_dir / "review_gate.py"
    stub_gate.write_text(
        "import os, sys\n"
        "if '--preflight' in sys.argv:\n"
        "    if os.environ.get('FAIL_PREFLIGHT') == '1':\n"
        "        sys.stderr.write('review_gate: refusing to post as user account\\n')\n"
        "        sys.exit(1)\n"
        "    sys.exit(0)\n"
        "print('stub background run:', ' '.join(sys.argv[1:]))\n"
    )

    base_env = {k: v for k, v in os.environ.items() if k != "UNITARES_GITHUB_CHILD"}

    # 1) Inside unitares-github (UNITARES_GITHUB_CHILD=1), --background refuses synchronously (exit 2).
    res_child = subprocess.run(
        ["bash", str(review_sh), "--background", "--reviewer", "codex"],
        cwd=proj,
        env={**base_env, "UNITARES_GITHUB_CHILD": "1"},
        capture_output=True,
        text=True,
    )
    assert res_child.returncode == 2
    assert "cannot detach inside unitares-github" in res_child.stderr
    assert not (proj / ".review-cache").exists()

    # 2) Unwrapped credential preflight failure exits 1 synchronously BEFORE detaching or creating a log.
    res_fail = subprocess.run(
        ["bash", str(review_sh), "--background", "--reviewer", "codex"],
        cwd=proj,
        env={**base_env, "FAIL_PREFLIGHT": "1"},
        capture_output=True,
        text=True,
    )
    assert res_fail.returncode == 1
    assert "refusing to post as user account" in res_fail.stderr
    assert "running in background" not in res_fail.stdout
    assert not (proj / ".review-cache").exists()

    # 3) Multiple background launches in the same second produce distinct log files (both cross-provider and same-provider).
    r1 = subprocess.run(
        ["bash", str(review_sh), "--background", "--reviewer", "codex"],
        cwd=proj, env=base_env, capture_output=True, text=True, check=True,
    )
    r2 = subprocess.run(
        ["bash", str(review_sh), "--background", "--reviewer", "antigravity"],
        cwd=proj, env=base_env, capture_output=True, text=True, check=True,
    )
    r3 = subprocess.run(
        ["bash", str(review_sh), "--background", "--reviewer", "codex"],
        cwd=proj, env=base_env, capture_output=True, text=True, check=True,
    )
    assert "running in background" in r1.stdout
    assert "running in background" in r2.stdout
    assert "running in background" in r3.stdout
    time.sleep(0.2)
    logs = sorted(p.name for p in (proj / ".review-cache").glob("review-*.log"))
    assert len(logs) == 3, f"expected 3 distinct log files, got {logs}"
    assert any("-codex" in name for name in logs)
    assert any("-antigravity" in name for name in logs)


def test_joining_busy_second_family_waits_for_completion_not_first_family_record(repo, monkeypatch, capsys):
    head = _git(repo, "rev-parse", "HEAD")
    base = _git(repo, "rev-parse", "master")
    key = rg.diff_key(base, head)

    comments = [
        _app_comment(
            _full_rec(key, "CLEAN", 0, False, "codex", head=head, base=base, review_id="r-codex"),
            text="Codex clean pass.\nVERDICT: CLEAN",
            url="https://github.com/o/r/pull/70#issuecomment-1",
            created_at="2026-11-28T00:00:01Z",
        ),
    ]

    monkeypatch.setattr(rg, "_resolve", lambda a: (70, "o/r", key, "gemini/feature"))
    monkeypatch.setattr(rg, "changed_paths", lambda *a: ["a.txt"])
    monkeypatch.setattr(rg, "base_policy_paths", lambda *a: [])
    monkeypatch.setattr(rg, "pr_authors_or_unknown", lambda *a: {"google"})
    monkeypatch.setattr(rg, "pr_comments", lambda *a: list(comments))
    monkeypatch.setattr(rg, "run_reviewer", lambda *a: pytest.fail("joiner must never launch a second reviewer"))

    orig_sleep = time.sleep
    sleep_ticks = 0
    spun_multiple_iterations = threading.Event()

    def tracked_sleep(s):
        nonlocal sleep_ticks
        if s >= 0.02:  # cmd_review's outer wait loop sleep (not review_lock's 5ms probe retry)
            sleep_ticks += 1
            if sleep_ticks >= 3:
                spun_multiple_iterations.set()
        orig_sleep(min(s, 0.02))

    monkeypatch.setattr(rg.time, "sleep", tracked_sleep)

    # 1) While pr-70-anthropic is held by an in-flight Claude run, a second `--reviewer claude`
    #    MUST keep waiting across multiple loop iterations (never returning codex's CLEAN!),
    #    then return Claude's FINDINGS(1) once published and unlocked!
    joiner_returned = threading.Event()
    joiner_rc: list[int] = []

    def joiner():
        rc = rg.cmd_review(SimpleNamespace(base="master", budget=10, fresh=False, full=False, reviewer="claude"))
        joiner_rc.append(rc)
        joiner_returned.set()

    with rg.review_lock("pr-70-anthropic") as fam_lock:
        assert fam_lock.held
        fam_lock.write_meta({"head": head, "key": key, "family": "anthropic", "reviewer": "claude", "scope": "full"})
        t = threading.Thread(target=joiner)
        t.start()
        assert spun_multiple_iterations.wait(timeout=3.0), "joiner did not enter wait loop"
        assert not joiner_returned.is_set(), "joiner returned codex CLEAN prematurely while claude lock was still held!"
        with rg.review_lock("pr-70", blocking=True, timeout=2.0):
            comments.append(
                _app_comment(
                    _full_rec(key, "FINDINGS", 1, False, "claude", head=head, base=base, review_id="r-claude-1"),
                    text="[P1] a.txt:1 defect found by claude.\nVERDICT: FINDINGS(1)",
                    url="https://github.com/o/r/pull/70#issuecomment-2",
                    created_at="2026-11-28T00:00:02Z",
                )
            )

    t.join(timeout=3.0)
    assert joiner_rc == [1]
    out_findings = capsys.readouterr().out
    assert "NOT RUN" not in out_findings
    assert "defect found by claude" in out_findings

    # 2) If the joined Claude run instead posts FAILED (or exits without completing), the joiner
    #    MUST return UNREVIEWED (2) rather than returning codex's earlier CLEAN (0)!
    comments[:] = comments[:1]  # keep only codex CLEAN
    sleep_ticks = 0
    spun_multiple_iterations.clear()
    failed_rc: list[int] = []

    def joiner_on_failed():
        failed_rc.append(rg.cmd_review(SimpleNamespace(base="master", budget=10, fresh=False, full=False, reviewer="claude")))

    with rg.review_lock("pr-70-anthropic") as fam_lock2:
        assert fam_lock2.held
        fam_lock2.write_meta({"head": head, "key": key, "family": "anthropic", "reviewer": "claude", "scope": "full"})
        t2 = threading.Thread(target=joiner_on_failed)
        t2.start()
        assert spun_multiple_iterations.wait(timeout=3.0)
        with rg.review_lock("pr-70", blocking=True, timeout=2.0):
            comments.append(
                _app_comment(
                    _full_rec(key, "FAILED", 0, False, "claude", head=head, base=base, review_id="r-claude-fail"),
                    text="Claude timed out",
                    url="https://github.com/o/r/pull/70#issuecomment-3",
                    created_at="2026-11-28T00:00:03Z",
                )
            )

    t2.join(timeout=3.0)
    assert failed_rc == [rg.UNREVIEWED]
    assert "joined claude review did not record a completed result" in capsys.readouterr().out


def test_unclassified_inflight_budget_resumable_delivery_and_unwritable_cache(repo, tmp_path, monkeypatch, capsys):
    import os
    import shutil

    head = _git(repo, "rev-parse", "HEAD")
    base = _git(repo, "rev-parse", "master")
    key = rg.diff_key(base, head)

    # 1) Unclassified active local review (e.g. Qwen with family=None on pr-80-local) MUST reserve a full cycle!
    prior_two = rg.count_review_cycles([
        (100.0, "1" * 40, [], "old1", "openai"),
        (200.0, "2" * 40, [], "old2", "openai"),
    ])
    monkeypatch.setattr(rg, "_resolve", lambda a: (80, "o/r", key, "gemini/feature"))
    monkeypatch.setattr(rg, "changed_paths", lambda *a: ["a.txt"])
    monkeypatch.setattr(rg, "base_policy_paths", lambda *a: [])
    monkeypatch.setattr(rg, "pr_comments", lambda *a: [])
    monkeypatch.setattr(rg, "pr_rounds", lambda *a: prior_two)
    monkeypatch.setattr(rg, "run_reviewer", lambda *a: pytest.fail("must not bypass 3-cycle cap while Qwen holds cycle 3"))

    with rg.review_lock("pr-80-local") as qwen_lock:
        assert qwen_lock.held
        qwen_lock.write_meta({
            "run_id": "qwen-run-1",
            "head": head, "key": key, "family": None,
            "reviewer": "qwen-local", "scope": "full", "started_at": 300.0,
        })
        budgeted = rg.inflight_budget_rounds(prior_two, 80, "anthropic")
        assert budgeted.count == 3, "unclassified active run must reserve cycle 3"
        budgeted_unclass = rg.inflight_budget_rounds(prior_two, 80, None)
        assert budgeted_unclass.count == 3, "unclassified caller must also count peer unclassified active run"
        rc_capped = rg.cmd_review(SimpleNamespace(base="master", budget=10, fresh=True, full=True, reviewer="claude"))
        assert rc_capped == rg.UNREVIEWED
        assert "cycle budget exhausted" in capsys.readouterr().out

    # Simulated SIGKILL leaving stale unclassified metadata on pr-80-local.lock:
    # acquiring pr-80-local directly (like review_local.py) resets the lock to "{}"
    # so the new holder never counts its predecessor's dead run!
    qwen_lock.path.write_text(json.dumps({
        "run_id": "dead-qwen-sigkill",
        "head": head, "key": key, "family": None,
        "reviewer": "qwen-local", "scope": "full", "started_at": 305.0,
    }))
    with rg.review_lock("pr-80-local") as next_qwen_lock:
        assert next_qwen_lock.held
        assert rg.inflight_budget_rounds(prior_two, 80, None).count == 2

    # 2) --respect-provider-cooldown (ship.sh --resume) keeps existing review on ordinary PRs and open FINDINGS,
    #    while still running a missing required family on sensitive diffs after CLEAN!
    clean_codex = _app_comment(_full_rec(key, "CLEAN", 0, False, "codex", head=head, base=base, review_id="r-c1"))
    finding_codex = _app_comment(
        _full_rec(key, "FINDINGS", 1, False, "codex", head=head, base=base, review_id="r-f1"),
        text="[P2] a.txt:1 minor.\nVERDICT: FINDINGS(1)",
    )
    ran: list[str] = []
    monkeypatch.setattr(rg, "review_with_fallback", lambda args, pr, k, rev: ran.append(rev) or 0)
    monkeypatch.setattr(rg, "pr_rounds", lambda *a: rg.CodexRounds())
    monkeypatch.setattr(rg, "pr_authors_or_unknown", lambda *a: {"google"})

    # Ordinary PR + CLEAN codex + --respect-provider-cooldown --reviewer claude -> keeps codex CLEAN (0), runs nothing!
    monkeypatch.setattr(rg, "pr_comments", lambda *a: [clean_codex])
    rc_res_clean = rg.cmd_review(SimpleNamespace(
        base="master", budget=10, fresh=False, full=False, reviewer="claude", respect_provider_cooldown=True,
    ))
    assert rc_res_clean == 0 and ran == []
    assert "resumable delivery keeps existing review" in capsys.readouterr().out

    # Sensitive PR + open FINDINGS codex + --respect-provider-cooldown --reviewer claude -> returns open finding (1), runs nothing!
    monkeypatch.setattr(rg, "base_policy_paths", lambda *a: ["a.txt"])
    monkeypatch.setattr(rg, "pr_comments", lambda *a: [finding_codex])
    rc_res_find = rg.cmd_review(SimpleNamespace(
        base="master", budget=10, fresh=False, full=False, reviewer="claude", respect_provider_cooldown=True,
    ))
    assert rc_res_find == 1 and ran == []
    assert "resumable delivery returns open findings" in capsys.readouterr().out

    # Sensitive PR + CLEAN codex + --respect-provider-cooldown --reviewer claude -> runs claude for required 2nd family!
    def post_clean_claude(args, pr, k, rev):
        ran.append(rev)
        args.completed_by = rev
        return 0

    monkeypatch.setattr(rg, "pr_comments", lambda *a: [clean_codex])
    monkeypatch.setattr(rg, "review_with_fallback", post_clean_claude)
    rc_res_sens = rg.cmd_review(SimpleNamespace(
        base="master", budget=10, fresh=False, full=False, reviewer="claude", respect_provider_cooldown=True,
    ))
    assert rc_res_sens == 0 and ran == ["claude"]

    # 3) review.sh --background fails immediately (no hang!) when .review-cache is unwritable.
    proj = tmp_path / "ro_proj"
    dev_dir = proj / "scripts" / "dev"
    dev_dir.mkdir(parents=True)
    shutil.copy2(ROOT / "scripts" / "dev" / "review.sh", dev_dir / "review.sh")
    (dev_dir / "review_gate.py").write_text("import sys\nsys.exit(0)\n")
    cache_dir = proj / ".review-cache"
    cache_dir.mkdir()
    cache_dir.chmod(0o500)
    try:
        base_env = {k: v for k, v in os.environ.items() if k != "UNITARES_GITHUB_CHILD"}
        proc = subprocess.run(
            ["bash", str(dev_dir / "review.sh"), "--background", "--reviewer", "codex"],
            cwd=proj, env=base_env, capture_output=True, text=True, timeout=5.0,
        )
        assert proc.returncode != 0
        assert "running in background" not in proc.stdout
    finally:
        cache_dir.chmod(0o700)


def test_fresh_rerun_joiners_return_unreviewed_on_failed_rerun_over_prior_clean(repo, monkeypatch, capsys):
    head = _git(repo, "rev-parse", "HEAD")
    base = _git(repo, "rev-parse", "master")
    key = rg.diff_key(base, head)

    prior_clean = _app_comment(
        _full_rec(key, "CLEAN", 0, False, "claude", head=head, base=base, review_id="r-old-clean"),
        text="Earlier clean pass.\nVERDICT: CLEAN",
        url="https://github.com/o/r/pull/90#issuecomment-1",
        created_at="2026-11-28T00:00:01Z",
    )
    comments = [prior_clean]

    monkeypatch.setattr(rg, "_resolve", lambda a: (90, "o/r", key, "gemini/feature"))
    monkeypatch.setattr(rg, "changed_paths", lambda *a: ["a.txt"])
    monkeypatch.setattr(rg, "base_policy_paths", lambda *a: [])
    monkeypatch.setattr(rg, "pr_authors_or_unknown", lambda *a: {"google"})
    monkeypatch.setattr(rg, "pr_comments", lambda *a: list(comments))
    monkeypatch.setattr(rg, "run_reviewer", lambda *a: pytest.fail("joiner must not launch duplicate reviewer"))

    orig_sleep = time.sleep
    joiners_polling = threading.Barrier(4, timeout=3.0)
    polled_threads: set[int] = set()

    def fast_sleep(s):
        if s >= 1.0:
            ident = threading.get_ident()
            if ident not in polled_threads:
                polled_threads.add(ident)
                joiners_polling.wait()
        orig_sleep(min(s, 0.02))

    monkeypatch.setattr(rg.time, "sleep", fast_sleep)

    # Case 1: Active --fresh rerun (with run_id) over prior CLEAN posts FAILED.
    # Both a --fresh joiner, a non-fresh --reviewer claude joiner, and a bare reviewer=None joiner
    # MUST return UNREVIEWED (2) rather than falling back to prior_clean (0)!
    outcomes: dict[str, int] = {}

    def run_joiner(label: str, fresh: bool, reviewer: str | None):
        outcomes[label] = rg.cmd_review(
            SimpleNamespace(base="master", budget=10, fresh=fresh, full=False, reviewer=reviewer)
        )

    with rg.review_lock("pr-90-anthropic") as active_fresh:
        assert active_fresh.held
        active_fresh.write_meta({
            "run_id": "r-fresh-fail",
            "head": head, "key": key, "family": "anthropic",
            "reviewer": "claude", "scope": "full",
        })
        threads = [
            threading.Thread(target=run_joiner, args=("fresh_joiner", True, "claude")),
            threading.Thread(target=run_joiner, args=("plain_joiner", False, "claude")),
            threading.Thread(target=run_joiner, args=("bare_fresh_joiner", True, None)),
        ]
        for t in threads:
            t.start()
        joiners_polling.wait()
        with rg.review_lock("pr-90", blocking=True, timeout=2.0):
            comments.append(
                _app_comment(
                    _full_rec(key, "FAILED", 0, False, "claude", head=head, base=base, review_id="r-fresh-fail"),
                    text="Provider quota exhausted during fresh rerun",
                    url="https://github.com/o/r/pull/90#issuecomment-2",
                    created_at="2026-11-28T00:00:02Z",
                )
            )

    for t in threads:
        t.join(timeout=3.0)
    assert outcomes == {
        "fresh_joiner": rg.UNREVIEWED,
        "plain_joiner": rg.UNREVIEWED,
        "bare_fresh_joiner": rg.UNREVIEWED,
    }

    # Case 2: Even without run_id in lock metadata, pre_join_sigs prevents prior_clean from masking FAILED.
    comments[:] = [prior_clean]
    polled_threads.clear()
    joiners_polling = threading.Barrier(2, timeout=3.0)
    no_id_rc: list[int] = []

    with rg.review_lock("pr-90-anthropic") as active_noid:
        assert active_noid.held
        active_noid.write_meta({"head": head, "key": key, "family": "anthropic", "reviewer": "claude", "scope": "full"})
        t_noid = threading.Thread(
            target=lambda: no_id_rc.append(
                rg.cmd_review(SimpleNamespace(base="master", budget=10, fresh=True, full=False, reviewer="claude"))
            )
        )
        t_noid.start()
        joiners_polling.wait()
        with rg.review_lock("pr-90", blocking=True, timeout=2.0):
            comments.append(
                _app_comment(
                    _full_rec(key, "FAILED", 0, False, "claude", head=head, base=base, review_id="r-noid-fail"),
                    text="Timed out",
                    url="https://github.com/o/r/pull/90#issuecomment-3",
                    created_at="2026-11-28T00:00:03Z",
                )
            )
    t_noid.join(timeout=3.0)
    assert no_id_rc == [rg.UNREVIEWED]
    capsys.readouterr()

    # Case 3: Joining a clean second-family run while another family's FINDINGS remain open still exits 1.
    comments[:] = [
        _app_comment(
            _full_rec(key, "FINDINGS", 1, False, "codex", head=head, base=base, review_id="r-codex-open"),
            text="[P1] a.txt:1 still open.\nVERDICT: FINDINGS(1)",
            url="https://github.com/o/r/pull/90#issuecomment-4",
            created_at="2026-11-28T00:00:04Z",
        )
    ]
    polled_threads.clear()
    joiners_polling = threading.Barrier(2, timeout=3.0)
    open_sibling_rc: list[int] = []

    with rg.review_lock("pr-90-anthropic") as active_second:
        assert active_second.held
        active_second.write_meta({
            "run_id": "r-claude-clean",
            "head": head, "key": key, "family": "anthropic",
            "reviewer": "claude", "scope": "full",
        })
        t_sec = threading.Thread(
            target=lambda: open_sibling_rc.append(
                rg.cmd_review(SimpleNamespace(base="master", budget=10, fresh=False, full=False, reviewer="claude"))
            )
        )
        t_sec.start()
        joiners_polling.wait()
        with rg.review_lock("pr-90", blocking=True, timeout=2.0):
            comments.append(
                _app_comment(
                    _full_rec(key, "CLEAN", 0, False, "claude", head=head, base=base, review_id="r-claude-clean"),
                    text="Claude clean.\nVERDICT: CLEAN",
                    url="https://github.com/o/r/pull/90#issuecomment-5",
                    created_at="2026-11-28T00:00:05Z",
                )
            )
    t_sec.join(timeout=3.0)
    assert open_sibling_rc == [1]
    out_sec = capsys.readouterr().out
    assert "joined claude review completed; showing active codex record on this diff" in out_sec


def test_cross_family_antigravity_lanes_do_not_cross_join(repo, monkeypatch, capsys):
    assert not rg._lock_matches_reviewer(
        {"family": "openai", "reviewer": "antigravity", "run_id": "r-1"}, "antigravity", "anthropic"
    )
    assert not rg._lock_matches_reviewer(
        {"family": "openai", "reviewer": "antigravity", "run_id": "r-1"}, "antigravity", "antigravity"
    )
    assert not rg._lock_matches_reviewer(
        {"family": None, "reviewer": "antigravity", "run_id": "r-unclass"}, "antigravity", "anthropic"
    )
    assert rg._lock_matches_reviewer(
        {"family": "anthropic", "reviewer": "antigravity", "run_id": "r-1"}, "antigravity", "anthropic"
    )
    assert rg._lock_matches_reviewer(
        {"family": None, "reviewer": "custom-cli", "run_id": "r-2"}, "custom-cli", "custom-cli"
    )

    head = _git(repo, "rev-parse", "HEAD")
    base = _git(repo, "rev-parse", "master")
    key = rg.diff_key(base, head)

    openai_clean = _app_comment(
        _full_rec(key, "CLEAN", 0, False, "gpt-oss-120b-medium", head=head, base=base, review_id="r-agy-openai"),
        text="OpenAI agy lane clean.\nVERDICT: CLEAN",
        url="https://github.com/o/r/pull/91#issuecomment-1",
        created_at="2026-12-01T00:00:01Z",
    )
    comments = [openai_clean]

    monkeypatch.setattr(rg, "_resolve", lambda a: (91, "o/r", key, "gemini/feature"))
    monkeypatch.setattr(rg, "changed_paths", lambda *a: ["a.txt"])
    monkeypatch.setattr(rg, "base_policy_paths", lambda *a: [])
    monkeypatch.setattr(rg, "pr_authors_or_unknown", lambda *a: {"google"})
    monkeypatch.setattr(rg, "pr_comments", lambda *a: list(comments))
    monkeypatch.setattr(rg, "agy_model_name", lambda: "claude-opus-5-5-high")
    monkeypatch.setattr(rg, "run_reviewer", lambda *a: pytest.fail("joiner must not launch duplicate reviewer"))

    orig_sleep = time.sleep
    b2_polling = threading.Barrier(2, timeout=3.0)
    seen: set[int] = set()

    def fast_sleep(s):
        if s >= 1.0:
            ident = threading.get_ident()
            if ident not in seen:
                seen.add(ident)
                b2_polling.wait()
        orig_sleep(min(s, 0.02))

    monkeypatch.setattr(rg.time, "sleep", fast_sleep)

    b2_rc: list[int] = []
    # OpenAI agy lane holds its lock with meta + run_id, while Anthropic agy B1 holds empty pr-91-anthropic.
    with rg.review_lock("pr-91-openai") as openai_lock:
        assert openai_lock.held
        openai_lock.write_meta({
            "run_id": "r-agy-openai",
            "head": head, "key": key, "family": "openai",
            "reviewer": "antigravity", "scope": "full",
        })
        with rg.review_lock("pr-91-anthropic") as anth_lock:
            assert anth_lock.held
            # Explicitly leave anth_lock metadata empty ({}) before write_meta.
            t_b2 = threading.Thread(
                target=lambda: b2_rc.append(
                    rg.cmd_review(SimpleNamespace(base="master", budget=10, fresh=False, full=False, reviewer="antigravity"))
                )
            )
            t_b2.start()
            b2_polling.wait()
            with rg.review_lock("pr-91", blocking=True, timeout=2.0):
                comments.append(
                    _app_comment(
                        _full_rec(key, "FAILED", 0, False, "claude-opus-5-5-high", head=head, base=base, review_id="r-agy-anth-fail"),
                        text="Anthropic agy lane failed",
                        url="https://github.com/o/r/pull/91#issuecomment-2",
                        created_at="2026-12-01T00:00:02Z",
                    )
                )
    t_b2.join(timeout=3.0)
    assert b2_rc == [rg.UNREVIEWED]
    capsys.readouterr()


def test_antigravity_open_findings_block_by_family_not_reviewer_name(repo, monkeypatch, capsys):
    head = _git(repo, "rev-parse", "HEAD")
    base = _git(repo, "rev-parse", "master")
    key = rg.diff_key(base, head)

    agy_google_finding = _full_rec(
        key, "FINDINGS", 1, False, "antigravity",
        model="gemini-4-carbon-high", head=head, base=base, review_id="r-agy-google",
    )
    comments = [
        _app_comment(
            agy_google_finding,
            text="[P1] a.txt:1 google agy finding.\nVERDICT: FINDINGS(1)",
            url="https://github.com/o/r/pull/92#issuecomment-1",
            created_at="2026-12-01T00:00:01Z",
        ),
    ]

    completed, blocked_fams, blocked_revs = rg.key_review_coverage(comments, key, sensitive=True)
    assert completed == {"google"}
    assert blocked_fams == {"google"}
    assert blocked_revs == set()

    monkeypatch.setattr(rg, "_resolve", lambda a: (92, "o/r", key, "codex/feature"))
    monkeypatch.setattr(rg, "changed_paths", lambda *a: ["a.txt"])
    monkeypatch.setattr(rg, "base_policy_paths", lambda *a: ["a.txt"])
    monkeypatch.setattr(rg, "pr_authors_or_unknown", lambda *a: {"openai"})
    monkeypatch.setattr(rg, "pr_comments", lambda *a: list(comments))

    active_model = ["gemini-4-carbon-high"]
    monkeypatch.setattr(rg, "agy_model_name", lambda: active_model[0])

    ran: list[str] = []

    def fake_review_with_fallback(args, pr, k, reviewer):
        ran.append(active_model[0])
        rec = _full_rec(
            key, "CLEAN", 0, False, reviewer,
            model=active_model[0], head=head, base=base, review_id="r-agy-anth",
        )
        comments.append(
            _app_comment(
                rec,
                text="All good from anthropic lane.\nVERDICT: CLEAN",
                url="https://github.com/o/r/pull/92#issuecomment-2",
                created_at="2026-12-01T00:00:02Z",
            )
        )
        args.completed_by = reviewer
        args.completed_model = active_model[0]
        return 0

    monkeypatch.setattr(rg, "review_with_fallback", fake_review_with_fallback)

    # Same family (google) still blocks on its open findings even with --fresh.
    rc_same = rg.cmd_review(SimpleNamespace(base="master", budget=30, fresh=True, full=False, reviewer="antigravity"))
    out_same = capsys.readouterr().out
    assert rc_same == 1
    assert ran == []
    assert "unresolved findings must be fixed or disposed before re-running this reviewer family" in out_same

    # Distinct unrun family (anthropic) via antigravity is NOT blocked by reviewer name and runs.
    active_model[0] = "claude-opus-5-5-high"
    rc_other = rg.cmd_review(SimpleNamespace(base="master", budget=30, fresh=True, full=False, reviewer="antigravity"))
    out_other = capsys.readouterr().out
    assert rc_other == 1
    assert ran == ["claude-opus-5-5-high"]
    assert rg.passing_families(comments, key) == {"anthropic"}
    assert rg.latest_matching(comments, key).review_id == "r-agy-google"
    assert "1 finding(s) need fixes or dispositions" in out_other

    # Repeating the now-recorded anthropic lane on this key skips instead of rerunning.
    ran.clear()
    rc_repeat = rg.cmd_review(SimpleNamespace(base="master", budget=30, fresh=False, full=False, reviewer="antigravity"))
    out_repeat = capsys.readouterr().out
    assert rc_repeat == 1
    assert ran == []
    assert "NOT RUN: --reviewer antigravity skipped" in out_repeat



