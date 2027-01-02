"""Tests for superseded review-record minimization and parallel two-family sweep dispatch."""
from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts" / "dev" / "review_gate.py"

_spec = importlib.util.spec_from_file_location("review_gate_min_par", SCRIPT)
assert _spec is not None and _spec.loader is not None
rg = importlib.util.module_from_spec(_spec)
sys.modules["review_gate_min_par"] = rg
_spec.loader.exec_module(rg)


def _trusted(body: str, *, node_id: str, url: str, association: str = "MEMBER") -> dict:
    return {
        "id": abs(hash((node_id, url))) % 10**9,
        "node_id": node_id,
        "html_url": url,
        "body": body,
        "author_association": association,
        "user": {"login": "unitares-agents[bot]", "type": "Bot", "id": 342195540},
        "performed_via_github_app": {"id": 12345},
    }


def _rec_body(key: str, verdict: str = "CLEAN", findings: int = 0, disposed: bool = False,
              reviewer: str = "codex", *, scope: str = "full", head: str = "h1",
              base: str = "b1", from_head: str = "", from_key: str = "") -> str:
    rec = rg.Record(
        key=key, verdict=verdict, findings=findings, disposed=disposed,
        reviewer=reviewer, head=head, base=base, scope=scope,
        from_head=from_head, from_key=from_key,
    )
    text = (
        "Examined all changed files and verified invariants thoroughly.\n"
        + (f"[P2] a.txt:1 minor issue.\nVERDICT: FINDINGS({findings})" if verdict == "FINDINGS" else "VERDICT: CLEAN")
    )
    return rg.render_body(rec, f"{verdict} ({reviewer})", text)


def _init_repo(tmp_path: Path, branch: str = "claude/fix") -> tuple[str, str, str, str, str, str]:
    """Create a 3-commit branch (base -> h1 -> h2 -> h3) and return (base, h1, h2, h3, k1, k2)."""
    subprocess.run(["git", "init", "-q", "-b", "master", str(tmp_path)], check=True)
    for k, v in (("user.name", "t"), ("user.email", "t@e"), ("commit.gpgsign", "false")):
        subprocess.run(["git", "-C", str(tmp_path), "config", k, v], check=True)
    (tmp_path / "a.txt").write_text("base\n")
    subprocess.run(["git", "-C", str(tmp_path), "add", "a.txt"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-qm", "base"], check=True)
    base = subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True).strip()
    subprocess.run(["git", "-C", str(tmp_path), "checkout", "-qb", branch], check=True)
    (tmp_path / "a.txt").write_text("v1\n")
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-qam", "v1"], check=True)
    h1 = subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True).strip()
    (tmp_path / "a.txt").write_text("v2\n")
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-qam", "v2"], check=True)
    h2 = subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True).strip()
    (tmp_path / "a.txt").write_text("v3\n")
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-qam", "v3"], check=True)
    h3 = subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True).strip()
    k1 = rg.diff_key(base, h1) if Path.cwd().resolve() == tmp_path.resolve() else ""
    k2 = rg.diff_key(base, h2) if Path.cwd().resolve() == tmp_path.resolve() else ""
    return base, h1, h2, h3, k1, k2


# ---------------------------------------------------------------------------
# 1. Superseded review-record minimization
# ---------------------------------------------------------------------------


def test_superseded_node_ids_preserves_real_followup_sources_and_later_anchors(tmp_path, monkeypatch):
    """Uses REAL followup_sources (unmocked) on real git commits, including native-anchored deltas."""
    monkeypatch.chdir(tmp_path)
    base, h1, h2, h3, _, _ = _init_repo(tmp_path)
    k1 = rg.diff_key(base, h1)
    k2 = rg.diff_key(base, h2)
    k3 = rg.diff_key(base, h3)
    k_old = "0" * 64
    k_carried = "9" * 64

    old_clean = _trusted(_rec_body(k_old, "CLEAN", reviewer="codex"),
                         node_id="IC_kwDOOldClean1", url="https://github.com/o/r/pull/1#issuecomment-1")
    # Carried comment: carry_records rewrote body key -> k3 and recorded _review_original_key = k_carried.
    carried_rec = _trusted(_rec_body(k3, "CLEAN", reviewer="codex"),
                           node_id="IC_kwDOCarried3", url="https://github.com/o/r/pull/1#issuecomment-3")
    carried_rec["_review_original_key"] = k_carried
    # Real primary full-review anchor at (h1, k1) + real intervening later full-review anchor at (h2, k2).
    anchor_h1 = _trusted(_rec_body(k1, "CLEAN", reviewer="codex", head=h1, base=base),
                         node_id="IC_kwDOAnchorH1", url="https://github.com/o/r/pull/1#issuecomment-4")
    later_h2 = _trusted(_rec_body(k2, "CLEAN", reviewer="antigravity", head=h2, base=base),
                        node_id="IC_kwDOLaterH2", url="https://github.com/o/r/pull/1#issuecomment-5")
    active_same_key = _trusted(_rec_body(k3, "FINDINGS", 1, reviewer="codex", head=h3, base=base),
                               node_id="IC_kwDOActive5", url="https://github.com/o/r/pull/1#issuecomment-6")
    human = _trusted("Looks great to me!", node_id="IC_kwDOHuman6",
                     url="https://github.com/o/r/pull/1#issuecomment-7")
    waiver = _trusted(f"<!-- {rg.WAIVER_MARKER} key={k_old} -->\nWaived.",
                      node_id="IC_kwDOWaiver7", url="https://github.com/o/r/pull/1#issuecomment-8")
    untrusted_old = _trusted(_rec_body(k_old, "CLEAN", reviewer="codex"),
                             node_id="IC_kwDOUntrust8", url="https://github.com/o/r/pull/1#issuecomment-9",
                             association="NONE")
    untrusted_old["performed_via_github_app"] = {"id": 999999}
    untrusted_old["user"] = {"login": "random-user", "type": "User", "id": 42}
    bad_node_id = _trusted(_rec_body(k_old, "CLEAN", reviewer="codex"),
                           node_id='IC_bad"injection', url="https://github.com/o/r/pull/1#issuecomment-10")

    fix_rec = rg.Record(
        key=k3, verdict="CLEAN", findings=0, disposed=False,
        reviewer="fix-verify:codex", head=h3, base=base,
        scope="fix", from_head=h1, from_key=k1,
    )
    comments = [
        old_clean, carried_rec, anchor_h1, later_h2, active_same_key,
        human, waiver, untrusted_old, bad_node_id,
    ]
    # 1) Active scope="fix" record protects BOTH real anchor_h1 and real later_h2 (and carried_rec even with empty equivalents).
    ids = rg._superseded_record_node_ids(comments, k3, equivalents=(), active_rec=fix_rec)
    assert ids == ["IC_kwDOOldClean1"]

    # 2) Existing scope="fix" comment on k3 protects anchors even when active_rec is a separate full review on k3!
    fix_comment = _trusted(
        _rec_body(k3, "CLEAN", reviewer="fix-verify:codex", scope="fix",
                  head=h3, base=base, from_head=h1, from_key=k1),
        node_id="IC_kwDOFixRec11", url="https://github.com/o/r/pull/1#issuecomment-11",
    )
    full_rec_k3 = rg.Record(key=k3, verdict="CLEAN", findings=0, disposed=False,
                            reviewer="antigravity", head=h3, base=base, scope="full")
    ids_with_existing_fix = rg._superseded_record_node_ids(
        comments + [fix_comment], k3, equivalents=(), active_rec=full_rec_k3,
    )
    assert ids_with_existing_fix == ["IC_kwDOOldClean1"]

    # 3) Native-anchored follow-up (h1 had NO issue-comment record; only later_h2 is an issue comment):
    #    later_h2 sits in h1..h3 and MUST still stay unminimized!
    comments_native_anchor = [c for c in comments if c is not anchor_h1]
    ids_native = rg._superseded_record_node_ids(
        comments_native_anchor, k3, equivalents=(), active_rec=fix_rec,
    )
    assert ids_native == ["IC_kwDOOldClean1"]


def test_successive_publications_restore_outdated_anchor_when_followup_activates_it(tmp_path, monkeypatch):
    """H1 full review (A) -> H2 full review (B) minimizes H1 as outdated -> H3 scope=fix
    anchored to H1 restores H1 while leaving moderator-minimized (spam) comments untouched."""
    monkeypatch.chdir(tmp_path)
    base, h1, h2, h3, _, _ = _init_repo(tmp_path)
    k1 = rg.diff_key(base, h1)
    k2 = rg.diff_key(base, h2)
    k3 = rg.diff_key(base, h3)

    # Stateful fake GitHub comment minimization store: node_id -> (isMinimized, minimizedReason)
    state: dict[str, tuple[bool, str | None]] = {
        "IC_kwDOH1Clean": (False, None),
        "IC_kwDOH2Clean": (False, None),
        "IC_kwDOH1Spam": (True, "spam"),
    }

    real_launch = rg._launch

    def fake_launch(cmd, **kwargs):
        if cmd[:3] != ["gh", "api", "graphql"]:
            return real_launch(cmd, **kwargs)
        q = cmd[-1]
        if q.startswith("query=query"):
            ids = re.findall(r'"(IC_[^"]+)"', q)
            nodes = [
                {"id": nid, "isMinimized": state[nid][0], "minimizedReason": state[nid][1]}
                for nid in ids if nid in state
            ]
            return SimpleNamespace(returncode=0, stdout=json.dumps({"data": {"nodes": nodes}}), stderr="")
        if "unminimizeComment(" in q:
            out = {}
            for j, nid in enumerate(re.findall(r'subjectId: "(IC_[^"]+)"', q)):
                state[nid] = (False, None)
                out[f"u{j}"] = {"unminimizedComment": {"isMinimized": False}}
            return SimpleNamespace(returncode=0, stdout=json.dumps({"data": out}), stderr="")
        if "minimizeComment(" in q:
            out = {}
            for j, nid in enumerate(re.findall(r'subjectId: "(IC_[^"]+)"', q)):
                # Live GitHub GraphQL IssueComment.minimizedReason returns uppercase "OUTDATED".
                state[nid] = (True, "OUTDATED")
                out[f"m{j}"] = {"minimizedComment": {"isMinimized": True}}
            return SimpleNamespace(returncode=0, stdout=json.dumps({"data": out}), stderr="")
        raise AssertionError(f"unexpected graphql query: {q}")

    monkeypatch.setattr(rg, "_launch", fake_launch)
    c_h1 = _trusted(_rec_body(k1, "CLEAN", reviewer="codex", head=h1, base=base),
                    node_id="IC_kwDOH1Clean", url="https://github.com/o/r/pull/1#issuecomment-1")
    c_h1_spam = _trusted(_rec_body(k1, "CLEAN", reviewer="codex", head=h1, base=base),
                         node_id="IC_kwDOH1Spam", url="https://github.com/o/r/pull/1#issuecomment-9")
    c_h2 = _trusted(_rec_body(k2, "CLEAN", reviewer="antigravity", head=h2, base=base),
                    node_id="IC_kwDOH2Clean", url="https://github.com/o/r/pull/1#issuecomment-2")

    # Step 1: H2 full review posts -> minimizes H1 as outdated.
    live_head = {"headRefOid": h2}
    monkeypatch.setattr(rg, "pr_view", lambda pr: dict(live_head))
    rec_h2 = rg.Record(key=k2, verdict="CLEAN", findings=0, disposed=False,
                       reviewer="antigravity", head=h2, base=base, scope="full")
    assert rg.minimize_superseded_records(1, rec_h2, [c_h1, c_h1_spam], equivalents=()) == 1
    assert state["IC_kwDOH1Clean"] == (True, "OUTDATED")
    assert state["IC_kwDOH1Spam"] == (True, "spam")

    # Step 2: Revert back to K1 (same diff key as H1 while H2 record still exists) ->
    #         minimizes H2 as outdated AND restores H1 (OUTDATED), leaving spam collapsed.
    live_head["headRefOid"] = h1
    rec_h1_again = rg.Record(key=k1, verdict="CLEAN", findings=0, disposed=False,
                             reviewer="antigravity", head=h1, base=base, scope="full")
    assert rg.minimize_superseded_records(1, rec_h1_again, [c_h1, c_h1_spam, c_h2], equivalents=()) == 1
    assert state["IC_kwDOH1Clean"] == (False, None)
    assert state["IC_kwDOH2Clean"] == (True, "OUTDATED")
    assert state["IC_kwDOH1Spam"] == (True, "spam")

    # Step 3: H2 re-minimizes H1, then H3 scope=fix follow-up anchored to H1 restores BOTH H1 and H2
    #         while leaving moderator-minimized spam comment collapsed.
    live_head["headRefOid"] = h2
    assert rg.minimize_superseded_records(1, rec_h2, [c_h1, c_h1_spam, c_h2], equivalents=()) == 1
    assert state["IC_kwDOH1Clean"] == (True, "OUTDATED")
    assert state["IC_kwDOH2Clean"] == (False, None)

    live_head["headRefOid"] = h3
    rec_h3 = rg.Record(key=k3, verdict="CLEAN", findings=0, disposed=False,
                       reviewer="fix-verify:codex", head=h3, base=base,
                       scope="fix", from_head=h1, from_key=k1)
    assert rg.minimize_superseded_records(1, rec_h3, [c_h1, c_h1_spam, c_h2], equivalents=()) == 0
    assert state["IC_kwDOH1Clean"] == (False, None)
    assert state["IC_kwDOH2Clean"] == (False, None)
    assert state["IC_kwDOH1Spam"] == (True, "spam")


def test_minimize_comment_nodes_handles_already_minimized_partial_errors_and_bad_json(monkeypatch):
    launched: list[list[str]] = []

    def fake_launch(cmd, **kwargs):
        launched.append(cmd)
        assert "--input" not in cmd
        assert "@-" not in " ".join(cmd)
        assert kwargs.get("timeout") == rg._MINIMIZE_TIMEOUT_S
        query = cmd[-1]
        if query.startswith("query=query"):
            # Simulate HTTP 200 partial errors (exit 1 with valid partial data).
            payload = {
                "data": {
                    "nodes": [
                        {"id": "IC_kwDOAlready1", "isMinimized": True},
                        None,
                        {"id": "IC_kwDOOpen2", "isMinimized": False},
                        {"id": "IC_kwDOOpen3", "isMinimized": False},
                    ]
                },
                "errors": [{"message": "Could not resolve to a node"}],
            }
            return SimpleNamespace(returncode=1, stdout=json.dumps(payload), stderr="partial error")
        assert "minimizeComment" in query
        assert "classifier: OUTDATED" in query
        assert "IC_kwDOAlready1" not in query
        assert "IC_kwDOOpen2" in query and "IC_kwDOOpen3" in query
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps({
                "data": {
                    "m0": {"minimizedComment": {"isMinimized": True}},
                    "m1": {"minimizedComment": {"isMinimized": True}},
                }
            }),
            stderr="",
        )

    monkeypatch.setattr(rg, "_launch", fake_launch)
    assert rg._minimize_comment_nodes(["IC_kwDOAlready1", "IC_kwDOOpen2", "IC_kwDOOpen3"]) == 2
    assert len(launched) == 2

    # Non-dict JSON ("null" / "[]") raises cleanly without uncaught AttributeError.
    monkeypatch.setattr(rg, "_launch", lambda *a, **kw: SimpleNamespace(returncode=0, stdout="null", stderr=""))
    with pytest.raises(ValueError):
        rg._minimize_comment_nodes(["IC_kwDOOpen2"])

    # Total GraphQL failure (HTTP 200 with all-null data + errors, empty stderr) surfaces
    # the GraphQL error message instead of silently returning 0.
    monkeypatch.setattr(
        rg, "_launch",
        lambda *a, **kw: SimpleNamespace(
            returncode=1,
            stdout=json.dumps({
                "data": {"m0": None},
                "errors": [{"message": "Resource not accessible by integration"}],
            }),
            stderr="",
        ),
    )
    with pytest.raises(ValueError, match="Resource not accessible by integration"):
        rg._graphql_best_effort("mutation { m0: minimizeComment(...) }")


def test_real_base_merge_equivalents_preserved_and_minimized_rest_comments_still_read(tmp_path, monkeypatch):
    """End-to-end verification of GLM #3902 checks:
    1. Real `base_merge_equivalents(base, head)` returns `(key, commit)` pairs and preserves
       records carried across a diff-key-moving clean base merge while collapsing truly superseded records.
    2. `pr_comments`, `carry_records`, `failed_runs`, and `current_record` read GitHub's REST
       `issues/{pr}/comments` listing without filtering minimized comments.
    """
    monkeypatch.chdir(tmp_path)
    subprocess.run(["git", "init", "-q", "-b", "master", str(tmp_path)], check=True)
    for k, v in (("user.name", "t"), ("user.email", "t@e"), ("commit.gpgsign", "false")):
        subprocess.run(["git", "-C", str(tmp_path), "config", k, v], check=True)
    # Disjoint top/bottom lines in a shared file so a clean base merge moves diff_key!
    initial_lines = [f"line-{i}\n" for i in range(20)]
    (tmp_path / "shared.txt").write_text("".join(initial_lines))
    subprocess.run(["git", "-C", str(tmp_path), "add", "shared.txt"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-qm", "base"], check=True)
    base0 = subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True).strip()

    subprocess.run(["git", "-C", str(tmp_path), "checkout", "-qb", "gemini/feature"], check=True)
    draft_lines = list(initial_lines)
    draft_lines[19] = "feature-draft\n"
    (tmp_path / "shared.txt").write_text("".join(draft_lines))
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-qam", "draft"], check=True)
    h_draft = subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True).strip()
    k_draft = rg.diff_key(base0, h_draft)

    feat_lines = list(initial_lines)
    feat_lines[19] = "feature-final\n"
    (tmp_path / "shared.txt").write_text("".join(feat_lines))
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-qam", "final"], check=True)
    h_pre_merge = subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True).strip()
    k_pre_merge = rg.diff_key(base0, h_pre_merge)

    # Advance master on line 0 so merging master into gemini/feature is clean AND moves diff_key.
    subprocess.run(["git", "-C", str(tmp_path), "checkout", "-q", "master"], check=True)
    master_lines = list(initial_lines)
    master_lines[0] = "master-advance\n"
    (tmp_path / "shared.txt").write_text("".join(master_lines))
    subprocess.run(["git", "-C", str(tmp_path), "commit", "-qam", "master advance"], check=True)
    master_tip = subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True).strip()

    subprocess.run(["git", "-C", str(tmp_path), "checkout", "-q", "gemini/feature"], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "merge", "--no-edit", "-q", "master"], check=True)
    h_merged = subprocess.check_output(["git", "-C", str(tmp_path), "rev-parse", "HEAD"], text=True).strip()
    k_merged = rg.diff_key(master_tip, h_merged)
    assert k_merged != k_pre_merge

    # Unmocked base_merge_equivalents must return (k_pre_merge, h_pre_merge) key-first.
    real_eq = rg.base_merge_equivalents(master_tip, h_merged)
    assert real_eq == [(k_pre_merge, h_pre_merge)]

    superseded_draft = _trusted(
        _rec_body(k_draft, "FINDINGS", 1, False, "codex", head=h_draft, base=base0),
        node_id="IC_kwDODraftOld", url="https://github.com/o/r/pull/2#issuecomment-1",
    )
    carried_clean = _trusted(
        _rec_body(k_pre_merge, "CLEAN", 0, False, "codex", head=h_pre_merge, base=base0),
        node_id="IC_kwDOCarriedPreMerge", url="https://github.com/o/r/pull/2#issuecomment-2",
    )
    minimized_calls: list[tuple[list[str], list[str]]] = []
    monkeypatch.setattr(rg, "pr_view", lambda pr: {"headRefOid": h_merged})
    monkeypatch.setattr(
        rg, "_minimize_comment_nodes",
        lambda ids, *, restore_ids=(): minimized_calls.append((list(ids), list(restore_ids))) or len(ids),
    )
    rec_second_fam = rg.Record(
        key=k_merged, verdict="CLEAN", findings=0, disposed=False,
        reviewer="claude", head=h_merged, base=master_tip, scope="full",
    )
    # Call minimize_superseded_records with equivalents=None so it invokes REAL base_merge_equivalents!
    assert rg.minimize_superseded_records(2, rec_second_fam, [superseded_draft, carried_clean]) == 1
    assert minimized_calls == [(["IC_kwDODraftOld"], ["IC_kwDOCarriedPreMerge"])]

    # Verify pr_comments / failed_runs / current_record still count minimized REST entries.
    minimized_failed = _trusted(
        rg.render_body(
            rg.Record(key=k_draft, verdict="FAILED", findings=0, disposed=False, reviewer="codex"),
            "FAILED", "timeout",
        ),
        node_id="IC_kwDOMinFailed", url="https://github.com/o/r/pull/2#issuecomment-3",
    )
    minimized_failed["is_minimized"] = True
    minimized_failed["minimized_reason"] = "outdated"
    superseded_draft["is_minimized"] = True
    superseded_draft["minimized_reason"] = "outdated"
    monkeypatch.setattr(rg, "api_pages", lambda endpoint: [superseded_draft, minimized_failed])
    fetched = rg.pr_comments("o/r", 2)
    assert len(fetched) == 2
    assert rg.failed_runs(fetched, k_draft, "codex") == 1
    rec_open = rg.current_record("o/r", 2, k_draft, h_draft, fetched)
    assert rec_open is not None and rec_open.verdict == "FINDINGS" and not rec_open.disposed


def test_minimize_comment_nodes_skips_mutation_when_all_already_minimized(monkeypatch):
    launched: list[list[str]] = []

    def fake_launch(cmd, **kwargs):
        launched.append(cmd)
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"data": {"nodes": [{"id": "IC_kwDOAlready1", "isMinimized": True}]}}),
            stderr="",
        )

    monkeypatch.setattr(rg, "_launch", fake_launch)
    assert rg._minimize_comment_nodes(["IC_kwDOAlready1"]) == 0
    assert len(launched) == 1


def test_minimize_superseded_records_guards_failed_stale_head_missing_carry_and_errors(monkeypatch, capsys):
    k_old = "1" * 64
    k_active = "4" * 64
    comments = [_trusted(_rec_body(k_old, "CLEAN"), node_id="IC_kwDOOld1", url="https://g/1#1")]
    calls: list[list[str]] = []
    monkeypatch.setattr(rg, "_minimize_comment_nodes", lambda ids: calls.append(list(ids)) or len(ids))
    monkeypatch.setattr(rg, "pr_view", lambda pr: {"headRefOid": "h_live"})

    # 1) FAILED records must not minimize earlier comments.
    failed = rg.Record(key=k_active, verdict="FAILED", findings=0, disposed=False, reviewer="codex", head="h_live")
    assert rg.minimize_superseded_records(1, failed, comments, equivalents=()) == 0
    assert calls == []

    # 2) Stale head (live PR moved past rec.head) must NOT minimize newer active records!
    stale = rg.Record(key=k_active, verdict="CLEAN", findings=0, disposed=False, reviewer="codex", head="h_stale")
    assert rg.minimize_superseded_records(1, stale, comments, equivalents=()) == 0
    assert calls == []

    # 3) Missing _CARRY AND missing rec.base/rec.head fails safe (does not minimize with unknown equivalents).
    no_ctx = rg.Record(key=k_active, verdict="CLEAN", findings=0, disposed=False, reviewer="codex")
    assert rg.minimize_superseded_records(1, no_ctx, comments) == 0
    assert calls == []

    # 4) Unreadable git history fails safe.
    rec_git = rg.Record(key=k_active, verdict="CLEAN", findings=0, disposed=False,
                        reviewer="codex", head="h_live", base="b1")
    monkeypatch.setattr(rg, "changed_paths", lambda *a: None)
    assert rg.minimize_superseded_records(1, rec_git, comments) == 0
    assert calls == []

    # 5) GraphQL 403 / non-dict JSON error fails open with concise stderr note (never dumps query argv).
    monkeypatch.setattr(rg, "_minimize_comment_nodes", lambda ids: (_ for _ in ()).throw(ValueError("HTTP 403")))
    assert rg.minimize_superseded_records(1, rec_git, comments, equivalents=()) == 0
    err = capsys.readouterr().err
    assert "skipped minimizing superseded review comments: HTTP 403" in err


def test_post_record_minimizes_superseded_after_posting_using_carry_context(monkeypatch):
    k_old = "1" * 64
    k_active = "4" * 64
    events: list[str] = []
    monkeypatch.setattr(rg, "require_open", lambda pr: None)
    monkeypatch.setattr(rg, "pr_view", lambda pr: {"headRefOid": "h_live"})
    monkeypatch.setattr(rg, "post_comment", lambda pr, body: events.append("post"))
    monkeypatch.setattr(
        rg, "_minimize_comment_nodes",
        lambda ids, *, restore_ids=(): (
            events.append(f"min:{','.join(ids)}|restore:{','.join(restore_ids)}") or len(ids)
        ),
    )
    monkeypatch.setitem(rg._CARRY, ("o/r", 10), (k_active, []))

    # Same-key only -> zero GraphQL calls.
    same_key_comments = [_trusted(_rec_body(k_active, "CLEAN"), node_id="IC_kwDOSame1", url="https://g/1#1")]
    rec = rg.Record(key=k_active, verdict="CLEAN", findings=0, disposed=False, reviewer="codex", head="h_live")
    with rg._minimize_context(10, same_key_comments, repo="o/r"):
        rg.post_record(10, rec, "CLEAN", "Looks good.\nVERDICT: CLEAN")
    assert events == ["post"]

    # Older key present -> posts first, then minimizes older key and checks same-key for outdated restore.
    events.clear()
    mixed_comments = [
        _trusted(_rec_body(k_old, "CLEAN"), node_id="IC_kwDOOld1", url="https://g/1#1"),
        _trusted(_rec_body(k_active, "CLEAN"), node_id="IC_kwDOSame1", url="https://g/1#2"),
    ]
    with rg._minimize_context(10, mixed_comments, repo="o/r"):
        rg.post_record(10, rec, "CLEAN", "Looks good.\nVERDICT: CLEAN")
    assert events == ["post", "min:IC_kwDOOld1|restore:IC_kwDOSame1"]


# ---------------------------------------------------------------------------
# 2. Parallel two-family sweep dispatch & --parallel-peer
# ---------------------------------------------------------------------------


def _mock_sweep_pr(num: int = 7, *, branch: str = "claude/sensitive", requested: bool = True,
                   body: str = "") -> dict:
    return {
        "number": num,
        "headRefOid": "h" * 40,
        "headRefName": branch,
        "baseRefName": "master",
        "isDraft": requested,
        "body": body,
        "author": {"login": "unitares-agents[bot]"},
        "updatedAt": "2026-01-01T00:00:00Z",
        "labels": [{"name": "review-requested"}] if requested else [],
    }


def _setup_sweep_env(monkeypatch, prs: list[dict], *, sensitive: bool = True):
    by_num = {p["number"]: p for p in prs}
    monkeypatch.setattr(rg, "repo_slug", lambda: "owner/repo")
    monkeypatch.setattr(rg, "open_prs", lambda *a: list(prs))
    monkeypatch.setattr(rg, "sweep_candidates", lambda items, *a: items)
    monkeypatch.setattr(rg, "require_agent_credential", lambda: None)

    def fake_git(*a, **kw):
        if a and a[0] == "rev-parse":
            ref = a[-1]
            if ref.startswith("refs/review-gate/pr-"):
                return by_num[int(ref.rsplit("-", 1)[1])]["headRefOid"]
            return "b" * 40
        return ""

    monkeypatch.setattr(rg, "git", fake_git)
    monkeypatch.setattr(rg, "commit_author_families", lambda *a, **kw: set())
    monkeypatch.setattr(rg, "diff_key", lambda *a: "k" * 64)
    monkeypatch.setattr(rg, "base_merge_equivalents", lambda *a, **kw: [])
    monkeypatch.setattr(rg, "pr_comments", lambda *a: [])
    monkeypatch.setattr(rg, "current_record", lambda *a: None)
    monkeypatch.setattr(rg, "read_native", lambda *a: rg.NativeReview(records=[]))
    monkeypatch.setattr(rg, "native_activity_running", lambda *a: False)
    monkeypatch.setattr(rg, "native_enabled", lambda: False)
    monkeypatch.setattr(rg, "followup_candidate", lambda *a: None)
    monkeypatch.setattr(rg, "review_lock", lambda *a: SimpleNamespace(holder_alive=lambda: False))
    monkeypatch.setattr(rg, "provider_cooldown", lambda *a: None)
    monkeypatch.setattr(rg, "optional_cli_installed", lambda *a: True)
    monkeypatch.setattr(rg, "disabled_providers", lambda: {})
    monkeypatch.setattr(rg, "changed_paths", lambda *a: ["src/oauth_provider.py"] if sensitive else ["README.md"])
    monkeypatch.setattr(rg, "base_policy_paths", lambda *a: ["src/oauth_provider.py"])
    monkeypatch.setattr(rg, "_run", lambda *a, **kw: "")


def test_cmd_sweep_dispatches_two_families_in_parallel_without_fresh_and_propagates_agy_model(
        monkeypatch, tmp_path, capsys):
    pr = _mock_sweep_pr(7, branch="claude/sensitive", requested=True)
    _setup_sweep_env(monkeypatch, [pr], sensitive=True)
    monkeypatch.delenv("REVIEW_AGY_MODEL", raising=False)

    popen_calls: list[tuple[list[str], dict]] = []
    run_calls: list[list[str]] = []

    class FakeProc:
        def __init__(self, rc: int):
            self._rc = rc
            self._done = False
            self.pid = 99999

        def wait(self, timeout=None):
            self._done = True
            return self._rc

        def poll(self):
            return self._rc if self._done else None

    rcs = iter([rg.NEEDS_SECOND_FAMILY, 0])

    def fake_popen(cmd, **kw):
        popen_calls.append((cmd, kw))
        return FakeProc(next(rcs))

    monkeypatch.setattr(rg.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(rg.subprocess, "run", lambda cmd, **kw: run_calls.append(cmd) or SimpleNamespace(returncode=0))

    rc = rg.cmd_sweep(SimpleNamespace(
        reviewer=["codex", "antigravity"], quiet_minutes=0, dry_run=False,
        worktree=str(tmp_path / "wt"), agy_model="gemini-4-neon-high",
    ))
    out = capsys.readouterr().out
    assert rc == 0
    assert run_calls == []
    assert len(popen_calls) == 2
    assert [kw["env"]["UNITARES_REVIEWER"] for _, kw in popen_calls] == ["codex", "antigravity"]
    for (cmd, kw), expected_rev in zip(popen_calls, ["codex", "antigravity"]):
        assert cmd[cmd.index("--reviewer") + 1] == expected_rev
        assert "--fresh" not in cmd
        assert "--respect-provider-cooldown" in cmd
        assert "--parallel-peer" in cmd
        assert kw.get("start_new_session") is True
        assert kw["env"]["UNITARES_SWEEP_PREFETCHED"] == "origin/master:" + ("b" * 40)
    # agy_model propagated only to antigravity when lane is None.
    assert "--agy-model" not in popen_calls[0][0]
    assert popen_calls[1][0][popen_calls[1][0].index("--agy-model") + 1] == "gemini-4-neon-high"
    # Preserves review-sweep.sh's outside_candidates() boundary regex.
    assert re.search(r"^\[sweep\] PR #7 \(claude/sensitive\) needs (required family|review) via ", out, re.M)
    assert "(parallel)" in out


def test_cmd_sweep_parallel_gemini_pr_uses_codex_and_agy_anthropic_lane(monkeypatch, tmp_path):
    pr = _mock_sweep_pr(8, branch="gemini/cap", requested=True, body="Classification: capability\n")
    _setup_sweep_env(monkeypatch, [pr], sensitive=False)
    monkeypatch.delenv("REVIEW_AGY_MODEL", raising=False)

    popen_cmds: list[list[str]] = []

    class FakeProc:
        pid = 99998

        def wait(self, timeout=None):
            return 0

        def poll(self):
            return 0

    monkeypatch.setattr(rg.subprocess, "Popen", lambda cmd, **kw: popen_cmds.append(cmd) or FakeProc())
    rc = rg.cmd_sweep(SimpleNamespace(
        reviewer=["codex", "antigravity"], quiet_minutes=0, dry_run=False,
        worktree=str(tmp_path / "wt"),
    ))
    assert rc == 0
    assert len(popen_cmds) == 2
    assert popen_cmds[0][popen_cmds[0].index("--reviewer") + 1] == "codex"
    assert popen_cmds[1][popen_cmds[1].index("--reviewer") + 1] == "antigravity"
    assert popen_cmds[1][popen_cmds[1].index("--agy-model") + 1] == rg.AGY_FAMILY_MODELS["anthropic"]


@pytest.mark.parametrize("case", [
    "ordinary",
    "not_requested",
    "followup_exists",
    "codex_native_enabled",
    "codex_cooling_with_native",
    "codex_absent_cli_with_native",
])
def test_cmd_sweep_keeps_single_reviewer_when_parallel_must_not_expand(monkeypatch, tmp_path, case):
    pr = _mock_sweep_pr(9, branch="claude/fix", requested=(case != "not_requested"))
    _setup_sweep_env(monkeypatch, [pr], sensitive=(case != "ordinary"))
    monkeypatch.delenv("REVIEW_AGY_MODEL", raising=False)
    if case == "followup_exists":
        monkeypatch.setattr(rg, "followup_candidate", lambda *a: rg.Record("old", "CLEAN", 0, False, "codex"))
    elif case == "codex_native_enabled":
        monkeypatch.setattr(rg, "native_enabled", lambda: True)
    elif case == "codex_cooling_with_native":
        monkeypatch.setattr(rg, "native_enabled", lambda: True)
        monkeypatch.setattr(rg, "provider_cooldown", lambda p: "quota" if p == "codex" else None)
    elif case == "codex_absent_cli_with_native":
        monkeypatch.setattr(rg, "native_enabled", lambda: True)
        monkeypatch.setattr(rg, "optional_cli_installed", lambda p: p != "codex")

    run_calls: list[list[str]] = []
    monkeypatch.setattr(rg.subprocess, "run", lambda cmd, **kw: run_calls.append(cmd) or SimpleNamespace(returncode=0))
    monkeypatch.setattr(rg.subprocess, "Popen", lambda *a, **kw: pytest.fail("unexpected parallel Popen"))

    rc = rg.cmd_sweep(SimpleNamespace(
        reviewer=["codex", "antigravity"], quiet_minutes=0, dry_run=False,
        worktree=str(tmp_path / "wt"),
    ))
    assert rc == 0
    assert len(run_calls) == 1
    # Native route must NOT pass --reviewer/--respect-provider-cooldown on pass 1.
    if case in ("codex_native_enabled", "codex_cooling_with_native", "codex_absent_cli_with_native"):
        assert "--reviewer" not in run_calls[0]
        assert "--respect-provider-cooldown" not in run_calls[0]


@pytest.mark.parametrize("rcs,expected_rc", [
    ([rg.NEEDS_SECOND_FAMILY, 0], 0),
    ([1, 0], 1),
    ([1, 1], 1),
    ([rg.NEEDS_SECOND_FAMILY, rg.UNREVIEWED], 0),
    ([rg.BUDGET_HELD, rg.NEEDS_SECOND_FAMILY], 0),
    ([rg.BUDGET_HELD, rg.UNREVIEWED], rg.UNREVIEWED),
    ([rg.FOLLOWUP_HELD, rg.UNREVIEWED], rg.UNREVIEWED),
    ([rg.UNREVIEWED, rg.UNREVIEWED], rg.UNREVIEWED),
])
def test_cmd_sweep_parallel_exit_codes_never_leak_held_sentinels(monkeypatch, tmp_path, rcs, expected_rc):
    pr = _mock_sweep_pr(10, branch="claude/sec", requested=True)
    _setup_sweep_env(monkeypatch, [pr], sensitive=True)
    monkeypatch.delenv("REVIEW_AGY_MODEL", raising=False)
    it = iter(rcs)

    class FakeProc:
        pid = 99997

        def __init__(self, code):
            self._code = code

        def wait(self, timeout=None):
            return self._code

        def poll(self):
            return self._code

    monkeypatch.setattr(rg.subprocess, "Popen", lambda cmd, **kw: FakeProc(next(it)))
    rc = rg.cmd_sweep(SimpleNamespace(
        reviewer=["codex", "antigravity"], quiet_minutes=0, dry_run=False,
        worktree=str(tmp_path / "wt"),
    ))
    assert rc == expected_rc


def test_cmd_sweep_parallel_all_held_advances_to_next_pr(monkeypatch, tmp_path):
    pr1 = _mock_sweep_pr(11, branch="claude/first", requested=True)
    pr2 = _mock_sweep_pr(12, branch="claude/second", requested=True)
    _setup_sweep_env(monkeypatch, [pr1, pr2], sensitive=True)
    monkeypatch.delenv("REVIEW_AGY_MODEL", raising=False)

    seen_prs: list[str] = []
    outcomes = iter([rg.BUDGET_HELD, rg.BUDGET_HELD, 0, 0])

    class FakeProc:
        pid = 99996

        def __init__(self, code):
            self._code = code

        def wait(self, timeout=None):
            return self._code

        def poll(self):
            return self._code

    def fake_popen(cmd, **kw):
        seen_prs.append(cmd[cmd.index("--pr") + 1])
        return FakeProc(next(outcomes))

    monkeypatch.setattr(rg.subprocess, "Popen", fake_popen)
    rc = rg.cmd_sweep(SimpleNamespace(
        reviewer=["codex", "antigravity"], quiet_minutes=0, dry_run=False,
        worktree=str(tmp_path / "wt"),
    ))
    assert rc == 0
    assert seen_prs == ["11", "11", "12", "12"]


def test_run_sweep_parallel_stops_surviving_child_group_on_exception(monkeypatch, tmp_path):
    stopped: list[int] = []

    class FakeProc:
        def __init__(self, pid: int, fail_wait: bool = False):
            self.pid = pid
            self._fail_wait = fail_wait
            self._alive = True

        def poll(self):
            return None if self._alive else 0

        def wait(self, timeout=None):
            if self._fail_wait:
                self._fail_wait = False
                raise KeyboardInterrupt("stop")
            self._alive = False
            return 0

    procs = [FakeProc(1001, fail_wait=True), FakeProc(1002, fail_wait=False)]
    it = iter(procs)
    monkeypatch.setattr(rg.subprocess, "Popen", lambda *a, **kw: next(it))
    monkeypatch.setattr(rg, "_group_alive", lambda pgid: False)
    monkeypatch.setattr(rg, "_stop_child_group", lambda p: stopped.append(p.pid) or setattr(p, "_alive", False))

    with pytest.raises(KeyboardInterrupt):
        rg._run_sweep_parallel(7, tmp_path, [("codex", None), ("antigravity", None)], SimpleNamespace())
    assert stopped == [1001, 1002]


def test_parallel_peer_boundaries_in_cmd_review(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    base, h1, _, _, _, _ = _init_repo(tmp_path, branch="claude/fix")
    key = rg.diff_key(base, h1)
    # Check out h1 so HEAD matches finding_body.
    subprocess.run(["git", "-C", str(tmp_path), "checkout", "-q", h1], check=True)

    finding_body = _rec_body(key, "FINDINGS", 1, False, "codex", head=h1, base=base)
    comments = [_trusted(finding_body, node_id="IC_kwDOFind1", url="https://github.com/o/r/pull/60#issuecomment-1")]

    monkeypatch.setattr(rg, "_resolve", lambda a: (60, "o/r", key, "claude/fix"))
    monkeypatch.setattr(rg, "require_agent_credential", lambda: None)
    monkeypatch.setattr(rg, "require_open", lambda pr: None)
    monkeypatch.setattr(rg, "changed_paths", lambda *a: ["src/oauth_provider.py"])
    monkeypatch.setattr(rg, "base_policy_paths", lambda *a: ["src/oauth_provider.py"])
    monkeypatch.setattr(rg, "pr_authors_or_unknown", lambda *a: {"anthropic"})
    monkeypatch.setattr(rg, "waiver_reason_for", lambda *a: None)
    monkeypatch.setattr(rg, "pr_comments", lambda *a: list(comments))
    monkeypatch.setattr(rg, "read_native", lambda *a: rg.NativeReview(records=[]))
    monkeypatch.setattr(rg, "native_activity_running", lambda *a: False)
    monkeypatch.delenv("REVIEW_AGY_MODEL", raising=False)

    ran: list[str] = []
    monkeypatch.setattr(rg, "review_with_fallback", lambda a, pr, k, rev: ran.append(rev) or 0)

    # 1) Without --parallel-peer, --respect-provider-cooldown refuses to run over open findings.
    rc_no_peer = rg.cmd_review(SimpleNamespace(
        base="master", budget=30, fresh=False, full=False, reviewer="antigravity",
        respect_provider_cooldown=True, parallel_peer=False,
    ))
    assert rc_no_peer == 1 and ran == []
    assert "NOT RUN: --reviewer antigravity skipped" in capsys.readouterr().out

    # 2) Same family (codex) with --parallel-peer is STILL blocked by open findings.
    rc_same = rg.cmd_review(SimpleNamespace(
        base="master", budget=30, fresh=False, full=False, reviewer="codex",
        respect_provider_cooldown=True, parallel_peer=True,
    ))
    assert rc_same == 1 and ran == []
    assert "NOT RUN: --reviewer codex skipped" in capsys.readouterr().out

    # 3) Author family (claude) with --parallel-peer is STILL blocked.
    rc_author = rg.cmd_review(SimpleNamespace(
        base="master", budget=30, fresh=False, full=False, reviewer="claude",
        respect_provider_cooldown=True, parallel_peer=True,
    ))
    assert rc_author == 1 and ran == []
    assert "anthropic is a PR author family" in capsys.readouterr().out

    # 4) Non-sensitive diff with --parallel-peer does NOT bypass resumable-only open-findings rule.
    monkeypatch.setattr(rg, "changed_paths", lambda *a: ["README.md"])
    rc_nonsens = rg.cmd_review(SimpleNamespace(
        base="master", budget=30, fresh=False, full=False, reviewer="antigravity",
        respect_provider_cooldown=True, parallel_peer=True,
    ))
    assert rc_nonsens == 1 and ran == []
    capsys.readouterr()

    # 5) Sensitive diff + unrun non-author sibling with --parallel-peer DOES run (while keeping codex findings open).
    monkeypatch.setattr(rg, "changed_paths", lambda *a: ["src/oauth_provider.py"])
    rc_peer = rg.cmd_review(SimpleNamespace(
        base="master", budget=30, fresh=False, full=False, reviewer="antigravity",
        respect_provider_cooldown=True, parallel_peer=True,
    ))
    assert rc_peer == 1 and ran == ["antigravity"]


def test_sigterm_to_driver_forwards_cancellation_to_detached_reviewer_group(tmp_path):
    """Real subprocess test: SIGTERM sent to a review driver must kill and reap BOTH its
    start_new_session=True reviewer CLI leader AND any SIGTERM-ignoring descendant in that
    process group after the leader exits (Codex #3902 P2 rounds 1 & 3)."""
    import os
    import time

    pid_file = tmp_path / "reviewer.pid"
    desc_pid_file = tmp_path / "descendant.pid"
    stub_bin = tmp_path / "bin"
    stub_bin.mkdir()
    fake_cli = stub_bin / "claude"
    # Spawn a descendant in the same process group that IGNORES SIGTERM while the
    # leader exits immediately on SIGTERM, proving SIGKILL still targets the group.
    fake_cli.write_text(
        f"#!/bin/sh\n"
        f"echo $$ > {pid_file}\n"
        f"sh -c 'trap \"\" TERM; echo $$ > {desc_pid_file}; sleep 60' &\n"
        f"trap 'exit 0' TERM\n"
        f"while true; do sleep 1; done\n",
        encoding="utf-8",
    )
    fake_cli.chmod(0o755)

    driver_script = tmp_path / "driver.py"
    driver_script.write_text(
        "import importlib.util, sys\n"
        "from pathlib import Path\n"
        f"spec = importlib.util.spec_from_file_location('rg', {str(SCRIPT)!r})\n"
        "rg = importlib.util.module_from_spec(spec)\n"
        "sys.modules['rg'] = rg\n"
        "spec.loader.exec_module(rg)\n"
        f"rg.run_reviewer('claude', 'prompt', Path({str(tmp_path / 'out')!r}), 60)\n",
        encoding="utf-8",
    )
    (tmp_path / "out").mkdir()
    driver_env = {**os.environ, "PATH": f"{stub_bin}{os.pathsep}{os.environ.get('PATH', '')}"}
    driver = subprocess.Popen(
        [sys.executable, str(driver_script)],
        cwd=str(tmp_path),
        env=driver_env,
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    leader_pid: int | None = None
    desc_pid: int | None = None
    try:
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if (pid_file.exists() and pid_file.read_text().strip().isdigit()
                    and desc_pid_file.exists() and desc_pid_file.read_text().strip().isdigit()):
                leader_pid = int(pid_file.read_text().strip())
                desc_pid = int(desc_pid_file.read_text().strip())
                break
            assert driver.poll() is None, f"driver exited early: {driver.stderr.read()}"
            time.sleep(0.05)
        assert leader_pid is not None and desc_pid is not None, "detached reviewer + descendant did not start"
        # Confirm detached reviewer leader & SIGTERM-ignoring descendant share the detached pgid.
        os.kill(leader_pid, 0)
        os.kill(desc_pid, 0)
        assert os.getpgid(leader_pid) == leader_pid
        assert os.getpgid(desc_pid) == leader_pid
        assert leader_pid != driver.pid

        # Cancel the driver exactly as _run_sweep_parallel does.
        rg._terminate_and_reap_groups([driver], grace_s=10.0)
        assert driver.poll() is not None

        # BOTH the reviewer leader AND the SIGTERM-ignoring descendant must now be dead.
        with pytest.raises(ProcessLookupError):
            os.kill(leader_pid, 0)
        with pytest.raises(ProcessLookupError):
            os.kill(desc_pid, 0)
        assert not rg._group_alive(leader_pid)
    finally:
        if driver.poll() is None:
            rg._kill_child_group(driver)
            driver.wait(timeout=5)
        if leader_pid is not None:
            try:
                os.killpg(leader_pid, 9)
            except OSError:
                pass

