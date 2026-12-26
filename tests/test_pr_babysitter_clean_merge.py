"""Tests for stateless clean base-merge verification and pr-babysitter approval carry-forward."""

from __future__ import annotations

import base64
import importlib.util
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parent.parent
VERIFIER_PATH = REPO / "scripts/ops/verify_clean_base_merge.py"

spec = importlib.util.spec_from_file_location("verify_clean_base_merge", VERIFIER_PATH)
assert spec is not None and spec.loader is not None
verifier = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verifier)


def _blob_json(content: bytes) -> dict[str, Any]:
    return {
        "size": len(content),
        "encoding": "base64",
        "content": base64.b64encode(content).decode("ascii"),
    }


def _file(name: str, status: str, sha: str | None = None, *, prev: str | None = None, changes: int = 1) -> dict[str, Any]:
    entry: dict[str, Any] = {"filename": name, "status": status, "changes": changes}
    if sha is not None:
        entry["sha"] = sha
    if prev is not None:
        entry["previous_filename"] = prev
    return entry


class FakeGitHub:
    """In-memory mock for `verify_clean_base_merge.GitHubReader.api_json` and `tree_entry`."""

    def __init__(self) -> None:
        self.commits: dict[str, dict[str, Any]] = {}
        self.compares: dict[tuple[str, str], dict[str, Any]] = {}
        self.trees: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
        self.blobs: dict[str, bytes] = {}

    def add_commit(self, sha: str, parents: list[str], tree_sha: str = "tree0") -> None:
        self.commits[sha] = {
            "sha": sha,
            "parents": [{"sha": p} for p in parents],
            "commit": {"tree": {"sha": tree_sha}},
        }

    def add_compare(
        self,
        base: str,
        head: str,
        *,
        status: str = "ahead",
        behind_by: int | None = None,
        mb: str = "mb",
        files: list[dict[str, Any]] | None = None,
    ) -> None:
        self.compares[(base, head)] = {
            "status": status,
            "behind_by": (0 if status in ("ahead", "identical") else 1) if behind_by is None else behind_by,
            "merge_base_commit": {"sha": mb},
            "files": files or [],
        }

    def add_tree(self, ref: str, path: str, sha: str, mode: str = "100644", kind: str = "blob") -> None:
        parent_dir, _, name = path.rpartition("/")
        self.trees.setdefault((ref, parent_dir), {})[name] = {"path": name, "mode": mode, "type": kind, "sha": sha}

    def add_blob(self, sha: str, content: bytes) -> None:
        self.blobs[sha] = content

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = self

        def fake_api_json(self_reader, path: str) -> dict[str, Any]:
            prefix = f"repos/{self_reader.repo}/"
            assert path.startswith(prefix), path
            rest = path[len(prefix):]
            if rest.startswith("commits/"):
                sha = rest.split("/", 1)[1]
                if sha not in fake.commits:
                    raise verifier.ProofFailed(f"missing commit {sha}")
                return fake.commits[sha]
            if rest.startswith("compare/"):
                pair = rest.split("/", 1)[1]
                a, b = pair.split("...", 1)
                if (a, b) not in fake.compares:
                    raise verifier.ProofFailed(f"missing compare {a}...{b}")
                return fake.compares[(a, b)]
            if rest.startswith("git/blobs/"):
                sha = rest.split("/", 2)[2]
                if sha not in fake.blobs:
                    raise verifier.ProofFailed(f"missing blob {sha}")
                return _blob_json(fake.blobs[sha])
            raise verifier.ProofFailed(f"unexpected api path: {path}")

        def fake_tree_entry(self_reader, ref: str, file_path: str) -> dict[str, Any] | None:
            parent_dir, _, name = file_path.rpartition("/")
            return fake.trees.get((ref, parent_dir), {}).get(name)

        monkeypatch.setattr(verifier.GitHubReader, "api_json", fake_api_json)
        monkeypatch.setattr(verifier.GitHubReader, "tree_entry", fake_tree_entry)


def _setup_clean_overlap(fg: FakeGitHub) -> None:
    """P edits line 1; B edits line 5; M is the exact clean 3-way merge."""
    mb_bytes = b"line1\nline2\nline3\nline4\nline5\n"
    p_bytes = b"line1-pr\nline2\nline3\nline4\nline5\n"
    b_bytes = b"line1\nline2\nline3\nline4\nline5-master\n"
    m_bytes = b"line1-pr\nline2\nline3\nline4\nline5-master\n"
    fg.add_commit("m1", ["p1", "b1"])
    fg.add_compare("b1", "master", status="identical", mb="b1")
    fg.add_compare("p1", "m1", mb="p1", files=[_file("src/a.py", "modified", "aaaa4")])
    fg.add_compare("p1", "b1", mb="mb1", files=[_file("src/a.py", "modified", "aaaa3")])
    fg.add_compare("b1", "p1", mb="mb1", files=[_file("src/a.py", "modified", "aaaa2")])
    fg.add_tree("mb1", "src/a.py", "aaaa1")
    fg.add_tree("p1", "src/a.py", "aaaa2")
    fg.add_tree("b1", "src/a.py", "aaaa3")
    fg.add_tree("m1", "src/a.py", "aaaa4")
    fg.add_blob("aaaa1", mb_bytes)
    fg.add_blob("aaaa2", p_bytes)
    fg.add_blob("aaaa3", b_bytes)
    fg.add_blob("aaaa4", m_bytes)


def test_clean_overlapping_three_way_merge_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    fg = FakeGitHub()
    _setup_clean_overlap(fg)
    fg.install(monkeypatch)
    verifier.verify_chain("o/r", "master", "p1", "m1")


def test_stacked_parent_landing_identical_files_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    # Mirrors #3680 / #3664: parent's files exist identically in both P and B,
    # so they vanish from compare(master...M) and are absent from compare(P..M).
    fg = FakeGitHub()
    fg.add_commit("m1", ["p1", "b1"])
    fg.add_compare("b1", "master", status="ahead", mb="b1")
    fg.add_compare("p1", "m1", mb="p1", files=[_file("unrelated.py", "added", "bbbb1")])
    fg.add_compare("p1", "b1", mb="mb1", files=[
        _file("parent.md", "modified", "cccc1"),
        _file("unrelated.py", "added", "bbbb1"),
    ])
    fg.add_compare("b1", "p1", mb="mb1", files=[
        _file("parent.md", "modified", "cccc1"),
        _file("child.py", "added", "dddd1"),
    ])
    fg.add_tree("p1", "parent.md", "cccc1")
    fg.add_tree("b1", "parent.md", "cccc1")
    fg.add_tree("b1", "unrelated.py", "bbbb1")
    fg.add_tree("m1", "unrelated.py", "bbbb1")
    fg.install(monkeypatch)
    verifier.verify_chain("o/r", "master", "p1", "m1")


def test_multi_hop_clean_merge_chain_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    fg = FakeGitHub()
    # Hop 1: p1 + b1 -> m1; Hop 2: m1 + b2 -> m2
    fg.add_commit("m1", ["p1", "b1"])
    fg.add_commit("m2", ["m1", "b2"])
    fg.add_compare("b1", "master", status="ahead", mb="b1")
    fg.add_compare("b2", "master", status="identical", mb="b2")
    fg.add_compare("p1", "m1", mb="p1", files=[_file("f1.py", "added", "1111")])
    fg.add_compare("p1", "b1", mb="mb1", files=[_file("f1.py", "added", "1111")])
    fg.add_compare("b1", "p1", mb="mb1", files=[_file("pr.py", "added", "9999")])
    fg.add_tree("b1", "f1.py", "1111")
    fg.add_tree("m1", "f1.py", "1111")
    fg.add_compare("m1", "m2", mb="m1", files=[_file("f2.py", "added", "2222")])
    fg.add_compare("m1", "b2", mb="b1", files=[_file("f2.py", "added", "2222")])
    fg.add_compare("b2", "m1", mb="b1", files=[_file("pr.py", "added", "9999")])
    fg.add_tree("b2", "f2.py", "2222")
    fg.add_tree("m2", "f2.py", "2222")
    fg.install(monkeypatch)
    verifier.verify_chain("o/r", "master", "p1", "m2", max_hops=2)
    with pytest.raises(verifier.ProofFailed, match="within 1"):
        verifier.verify_chain("o/r", "master", "p1", "m2", max_hops=1)


def test_adversarial_conflict_resolution_disguised_as_merge_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    # Both P and B edit the same line (real conflict); M picks a manual resolution.
    fg = FakeGitHub()
    _setup_clean_overlap(fg)
    fg.add_blob("aaaa1", b"same\n")
    fg.add_blob("aaaa2", b"ours\n")
    fg.add_blob("aaaa3", b"theirs\n")
    fg.add_blob("aaaa4", b"ours\n")
    fg.install(monkeypatch)
    with pytest.raises(verifier.ProofFailed, match="git merge-file"):
        verifier.verify_chain("o/r", "master", "p1", "m1")


def test_adversarial_extra_edit_in_clean_overlap_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    # Merge could have merged cleanly, but M sneaks in an extra line.
    fg = FakeGitHub()
    _setup_clean_overlap(fg)
    fg.add_blob("aaaa4", b"line1-pr\nline2\nSNEAKY\nline4\nline5-master\n")
    fg.install(monkeypatch)
    with pytest.raises(verifier.ProofFailed, match="differs from clean git merge-file"):
        verifier.verify_chain("o/r", "master", "p1", "m1")


def test_adversarial_non_merge_commit_racing_after_merge_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    fg = FakeGitHub()
    fg.add_commit("c2", ["m1"])
    fg.install(monkeypatch)
    with pytest.raises(verifier.ProofFailed, match="not a two-parent merge"):
        verifier.verify_chain("o/r", "master", "p1", "c2")


def test_adversarial_non_base_second_parent_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    fg = FakeGitHub()
    _setup_clean_overlap(fg)
    fg.add_compare("b1", "master", status="diverged", mb="mb1")
    fg.install(monkeypatch)
    with pytest.raises(verifier.ProofFailed, match="not an ancestor"):
        verifier.verify_chain("o/r", "master", "p1", "m1")


def test_adversarial_extra_file_outside_base_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    fg = FakeGitHub()
    _setup_clean_overlap(fg)
    fg.add_compare("p1", "m1", mb="p1", files=[
        _file("src/a.py", "modified", "aaaa4"),
        _file("src/sneaky.py", "added", "beef"),
    ])
    fg.install(monkeypatch)
    with pytest.raises(verifier.ProofFailed, match="non-base paths"):
        verifier.verify_chain("o/r", "master", "p1", "m1")


def test_adversarial_add_add_and_modify_delete_and_mode_conflict_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    # Add/add with distinct content (no MB entry): must fail closed.
    fg = FakeGitHub()
    _setup_clean_overlap(fg)
    fg.trees.pop(("mb1", "src"), None)
    fg.install(monkeypatch)
    with pytest.raises(verifier.ProofFailed, match="add/add"):
        verifier.verify_chain("o/r", "master", "p1", "m1")

    # Modify/delete overlap: must fail closed.
    fg2 = FakeGitHub()
    _setup_clean_overlap(fg2)
    fg2.add_compare("p1", "b1", mb="mb1", files=[_file("src/a.py", "removed")])
    fg2.install(monkeypatch)
    with pytest.raises(verifier.ProofFailed, match="modify/delete"):
        verifier.verify_chain("o/r", "master", "p1", "m1")

    # Mode tampering on overlapping file: must fail closed.
    fg3 = FakeGitHub()
    _setup_clean_overlap(fg3)
    fg3.add_tree("m1", "src/a.py", "aaaa4", mode="100755")
    fg3.install(monkeypatch)
    with pytest.raises(verifier.ProofFailed, match="mode mismatch"):
        verifier.verify_chain("o/r", "master", "p1", "m1")

    # Mode tampering on a base-only (Rule B) file with identical blob content: must fail closed.
    fg4 = FakeGitHub()
    fg4.add_commit("m1", ["p1", "b1"])
    fg4.add_compare("b1", "master", status="identical", mb="b1")
    fg4.add_compare("p1", "m1", mb="p1", files=[_file("scripts/base.sh", "added", "bbbb1", changes=5)])
    fg4.add_compare("p1", "b1", mb="mb1", files=[_file("scripts/base.sh", "added", "bbbb1", changes=5)])
    fg4.add_compare("b1", "p1", mb="mb1", files=[_file("src/pr.py", "added", "cccc1", changes=3)])
    fg4.add_tree("b1", "scripts/base.sh", "bbbb1", mode="100644")
    fg4.add_tree("m1", "scripts/base.sh", "bbbb1", mode="100755")
    fg4.install(monkeypatch)
    with pytest.raises(verifier.ProofFailed, match="mode/type mismatch"):
        verifier.verify_chain("o/r", "master", "p1", "m1")


def test_truncated_compare_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    fg = FakeGitHub()
    _setup_clean_overlap(fg)
    fg.add_compare("p1", "b1", mb="mb1", files=[_file(f"f{i}.py", "added", f"{i:04x}") for i in range(300)])
    fg.install(monkeypatch)
    with pytest.raises(verifier.ProofFailed, match="truncated"):
        verifier.verify_chain("o/r", "master", "p1", "m1")


def test_adversarial_symlink_and_binary_and_protected_overlap_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    # Symlink (type="blob", mode="120000") overlap must never be text-merged.
    fg = FakeGitHub()
    _setup_clean_overlap(fg)
    for ref, sha in (("mb1", "aaaa1"), ("p1", "aaaa2"), ("b1", "aaaa3"), ("m1", "aaaa4")):
        fg.add_tree(ref, "src/a.py", sha, mode="120000", kind="blob")
    fg.install(monkeypatch)
    with pytest.raises(verifier.ProofFailed, match="non-regular"):
        verifier.verify_chain("o/r", "master", "p1", "m1")

    # Binary overlap containing NUL bytes must fail closed instead of calling git merge-file.
    fg2 = FakeGitHub()
    _setup_clean_overlap(fg2)
    fg2.add_blob("aaaa1", b"\x00line1\nline2\nline3\nline4\nline5\n")
    fg2.add_blob("aaaa2", b"\x00line1-pr\nline2\nline3\nline4\nline5\n")
    fg2.add_blob("aaaa3", b"\x00line1\nline2\nline3\nline4\nline5-master\n")
    fg2.add_blob("aaaa4", b"\x00line1-pr\nline2\nline3\nline4\nline5-master\n")
    fg2.install(monkeypatch)
    with pytest.raises(verifier.ProofFailed, match="binary"):
        verifier.verify_chain("o/r", "master", "p1", "m1")

    # True 3-way overlap on a forbidden second_family_paths glob must fail closed.
    fg3 = FakeGitHub()
    _setup_clean_overlap(fg3)
    fg3.install(monkeypatch)
    with pytest.raises(verifier.ProofFailed, match="protected path"):
        verifier.verify_chain("o/r", "master", "p1", "m1", forbid_overlap_globs=("src/*.py",))


def test_noop_merge_both_deleted_and_overlapping_rename(monkeypatch: pytest.MonkeyPatch) -> None:
    # Clean no-op base merge (matching tree sha) passes; tampered tree sha fails.
    fg = FakeGitHub()
    fg.add_commit("p1", ["p0"], tree_sha="tree_same")
    fg.add_commit("m1", ["p1", "b1"], tree_sha="tree_same")
    fg.add_compare("b1", "master", status="ahead", mb="b1")
    fg.add_compare("p1", "m1", mb="p1", files=[])
    fg.add_compare("p1", "b1", mb="b1", files=[])
    fg.add_compare("b1", "p1", mb="b1", files=[_file("pr.py", "added", "1111")])
    fg.install(monkeypatch)
    verifier.verify_chain("o/r", "master", "p1", "m1")

    fg.add_commit("m1", ["p1", "b1"], tree_sha="tree_tampered")
    with pytest.raises(verifier.ProofFailed, match="changed tree sha"):
        verifier.verify_chain("o/r", "master", "p1", "m1")

    # Both-deleted overlap passes when absent from compare(P..M), fails if reappeared.
    fg2 = FakeGitHub()
    fg2.add_commit("m1", ["p1", "b1"])
    fg2.add_compare("b1", "master", status="identical", mb="b1")
    fg2.add_compare("p1", "m1", mb="p1", files=[])
    fg2.add_compare("p1", "b1", mb="mb1", files=[_file("old.py", "removed")])
    fg2.add_compare("b1", "p1", mb="mb1", files=[_file("old.py", "removed")])
    fg2.install(monkeypatch)
    verifier.verify_chain("o/r", "master", "p1", "m1")

    fg2.add_compare("p1", "m1", mb="p1", files=[_file("old.py", "added", "dead")])
    with pytest.raises(verifier.ProofFailed, match="reappeared"):
        verifier.verify_chain("o/r", "master", "p1", "m1")

    # Overlapping rename fails closed.
    fg3 = FakeGitHub()
    fg3.add_commit("m1", ["p1", "b1"])
    fg3.add_compare("b1", "master", status="identical", mb="b1")
    fg3.add_compare("p1", "m1", mb="p1", files=[_file("new.py", "renamed", "2222", prev="old.py")])
    fg3.add_compare("p1", "b1", mb="mb1", files=[_file("new.py", "renamed", "2222", prev="old.py")])
    fg3.add_compare("b1", "p1", mb="mb1", files=[_file("old.py", "modified", "1111")])
    fg3.install(monkeypatch)
    with pytest.raises(verifier.ProofFailed, match="overlapping rename"):
        verifier.verify_chain("o/r", "master", "p1", "m1")


def test_tree_entry_recursive_and_truncated_tree_sha_fallback_and_transient_exit2(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        path = cmd[2]
        calls.append(path)
        if path.endswith("git/trees/ref_full?recursive=1"):
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"truncated": False, "tree": [{"path": "src/a.py", "mode": "100644", "type": "blob", "sha": "abcd"}]}), ""
            )
        if path.endswith("git/trees/ref_trunc?recursive=1"):
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"truncated": True, "tree": []}), "")
        if path.endswith("commits/ref_trunc"):
            return subprocess.CompletedProcess(cmd, 0, json.dumps({"sha": "ref_trunc", "commit": {"tree": {"sha": "aaaa"}}}), "")
        if path.endswith("git/trees/aaaa"):
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"truncated": False, "tree": [{"path": "src", "mode": "040000", "type": "tree", "sha": "bbbb"}]}), ""
            )
        if path.endswith("git/trees/bbbb"):
            return subprocess.CompletedProcess(
                cmd, 0, json.dumps({"truncated": False, "tree": [{"path": "a.py", "mode": "100644", "type": "blob", "sha": "cccc"}]}), ""
            )
        if path.endswith("commits/err502"):
            return subprocess.CompletedProcess(cmd, 1, "", "gh: Bad Gateway (HTTP 502)")
        return subprocess.CompletedProcess(cmd, 1, "", "gh: Not Found (HTTP 404)")

    monkeypatch.setattr(subprocess, "run", fake_run)
    reader = verifier.GitHubReader("o/r")
    assert reader.tree_entry("ref_full", "src/a.py") == {"path": "src/a.py", "mode": "100644", "type": "blob", "sha": "abcd"}
    assert reader.tree_entry("ref_full", "src/missing.py") is None
    # Truncated recursive tree walks tree SHAs component-by-component.
    assert reader.tree_entry("ref_trunc", "src/a.py") == {"path": "a.py", "mode": "100644", "type": "blob", "sha": "cccc"}
    assert reader.tree_entry("ref_trunc", "no/such/file.py") is None
    # 502 and 404 both raise TransientProofError -> CLI main() returns exit 2 (never cached permanently).
    assert verifier.main(["--repo", "o/r", "--base", "master", "--pinned", "p1", "--head", "err502"]) == 2
    assert verifier.main(["--repo", "o/r", "--base", "master", "--pinned", "p1", "--head", "missing404"]) == 2
    # Structural refusal (non-merge commit) returns definitive exit 1.
    assert verifier.main(["--repo", "o/r", "--base", "master", "--pinned", "p1", "--head", "ref_trunc"]) == 1


def test_git_merge_file_accepts_histogram_and_myers_clean_outputs() -> None:
    # 1. Real divergence where --diff-algorithm=histogram merges cleanly (exit 0)
    #    while Myers conflicts (exit 1): fails if histogram support is removed.
    hist_base = b"y\nx\na\na\ny\n}\n{\ny\n}\n}\n"
    hist_ours = b"y\nx\na\ny\n}\ny\ny\n}\n}\n}\n"
    hist_theirs = b"c\ny\nx\na\na\ny\n}\n{\ny\nx\n}\n}\n"
    hist_expected = b"c\ny\nx\na\ny\n}\ny\ny\nx\n}\n}\n}\n"
    verifier._git_merge_file_matches(hist_ours, hist_base, hist_theirs, hist_expected)
    with pytest.raises(verifier.ProofFailed, match="differs from clean git merge-file"):
        verifier._git_merge_file_matches(hist_ours, hist_base, hist_theirs, hist_expected + b"# extra\n")

    # 2. Real divergence where Myers merges cleanly (exit 0) while histogram
    #    conflicts (exit 1): fails if the Myers fallback is removed.
    myers_base = b"d\nx\na\nx\na\ny\ny\ny\nx\n\n"
    myers_ours = b"d\nx\na\nx\ny\nd\ny\ny\nx\n\n"
    myers_theirs = b"d\nx\nd\nx\na\ny\ny\n{\nx\n\n"
    myers_expected = b"d\nx\nd\nx\ny\nd\ny\n{\nx\n\n"
    verifier._git_merge_file_matches(myers_ours, myers_base, myers_theirs, myers_expected)
    with pytest.raises(verifier.ProofFailed, match="differs from clean git merge-file"):
        verifier._git_merge_file_matches(myers_ours, myers_base, myers_theirs, myers_expected + b"# extra\n")


@pytest.mark.skipif(shutil.which("jq") is None or shutil.which("bash") is None, reason="needs bash and jq")
def test_pr_babysitter_carries_approval_across_verified_clean_merge_and_rejects_unverified(tmp_path: Path) -> None:
    """End-to-end pr-babysitter.sh integration: stacked/overlapping base merge and agent clean merge."""
    # Import harness helpers directly from test_pr_babysitter_queue.
    q_spec = importlib.util.spec_from_file_location("test_pr_babysitter_queue", REPO / "tests/test_pr_babysitter_queue.py")
    assert q_spec is not None and q_spec.loader is not None
    qmod = importlib.util.module_from_spec(q_spec)
    q_spec.loader.exec_module(qmod)

    # Copy pr-babysitter.sh into a temp dir with a controllable verify_clean_base_merge.py
    # so we can assert exact Step 2 / Step 0 / Step 1 wiring without mocking 15 gh api routes.
    work_ops = tmp_path / "ops"
    work_ops.mkdir()
    script_copy = work_ops / "pr-babysitter.sh"
    shutil.copy2(REPO / "scripts/ops/pr-babysitter.sh", script_copy)
    verifier_stub = work_ops / "verify_clean_base_merge.py"
    allow_file = tmp_path / "allow_pairs"
    invocations_file = tmp_path / "verifier_invocations"
    verifier_stub.write_text(
        "import argparse, pathlib, sys, time\n"
        "p = argparse.ArgumentParser()\n"
        "for f in ('--repo','--base','--pinned','--head','--max-hops','--timeout'): p.add_argument(f)\n"
        "p.add_argument('--forbid-overlap-glob', action='append', default=[])\n"
        "a = p.parse_args()\n"
        f"with pathlib.Path({str(invocations_file)!r}).open('a') as fh: fh.write(f'{{a.pinned}} {{a.head}}\\n')\n"
        f"slow = pathlib.Path({str(tmp_path / 'slow_pairs')!r})\n"
        "if slow.exists() and f'{a.pinned} {a.head}' in slow.read_text().splitlines(): time.sleep(2); sys.exit(2)\n"
        f"transient = pathlib.Path({str(tmp_path / 'transient_pairs')!r})\n"
        "if transient.exists() and f'{a.pinned} {a.head}' in transient.read_text().splitlines(): sys.exit(2)\n"
        f"crash = pathlib.Path({str(tmp_path / 'crash_pairs')!r})\n"
        "if crash.exists() and f'{a.pinned} {a.head}' in crash.read_text().splitlines(): sys.exit(137)\n"
        f"pairs = pathlib.Path({str(allow_file)!r}).read_text().splitlines() if pathlib.Path({str(allow_file)!r}).exists() else []\n"
        "sys.exit(0 if f'{a.pinned} {a.head}' in pairs else 1)\n"
    )

    old_script = qmod.SCRIPT
    qmod.SCRIPT = script_copy
    try:
        for sub in (
            "t1", "t2_transient", "t2_crash_137", "t2_escalate", "t2_locked_out",
            "t2_budget_pin2", "t2_budget_defer", "t2_unreadable_policy", "t2_refused",
            "t2_config_invalidates_neg", "t2_proven", "t3_agent_clean", "t3_agent_next_tick",
            "t3_agent_real_commit", "t4_declared", "t4_declared_next", "t5_armed",
            "t5_armed_transient", "t5_armed_sneaky_push", "t5_step2_after_disarm", "t6_dry_run",
        ):
            (tmp_path / sub).mkdir()

        # 1. Tick 1: pin PR #1 at `aaa` (stacked on parent, diff = CHANGE_A).
        tl_github = qmod._timeline(labelled_min_ago=10, pushed_min_ago=20)
        calls, _ = qmod._run(
            tmp_path / "t1",
            [qmod._pr(1, head="aaa", state="BEHIND")],
            timelines={1: tl_github},
            compares={"aaa": qmod.CHANGE_A},
        )
        assert calls == ["api -X PUT repos/o/r/pulls/1/update-branch -f expected_head_sha=aaa"]
        state_file = tmp_path / "t1" / "state" / "approvals"

        # 2a. Transient verifier error (exit 2) and unexpected signal exit (137): defer WITHOUT
        # posting a permanent notice or caching negative; after UNREADABLE_TICKS consecutive failures
        # escalate with one notice and stop re-running.
        (tmp_path / "transient_pairs").write_text("aaa bbb\n")
        calls, out = qmod._run(
            tmp_path / "t2_transient",
            [qmod._pr(1, head="bbb")],
            timelines={1: tl_github},
            compares={"bbb": qmod.CHANGE_B},
            PR_QUEUE_STATE_FILE=str(state_file),
            PR_QUEUE_UNREADABLE_TICKS="3",
            PR_QUEUE_NOTIFY="1",
        )
        assert calls == []
        assert "temporarily unreadable (1 of 3)" in out
        assert not (state_file.parent / "approvals.merge-proof-neg").exists()
        (tmp_path / "transient_pairs").unlink()

        (tmp_path / "crash_pairs").write_text("aaa bbb\n")
        calls, out = qmod._run(
            tmp_path / "t2_crash_137",
            [qmod._pr(1, head="bbb")],
            timelines={1: tl_github},
            compares={"bbb": qmod.CHANGE_B},
            PR_QUEUE_STATE_FILE=str(state_file),
            PR_QUEUE_UNREADABLE_TICKS="3",
            PR_QUEUE_NOTIFY="1",
        )
        assert calls == []
        assert "temporarily unreadable (2 of 3)" in out
        assert not (state_file.parent / "approvals.merge-proof-neg").exists()

        calls, out = qmod._run(
            tmp_path / "t2_escalate",
            [qmod._pr(1, head="bbb")],
            timelines={1: tl_github},
            compares={"bbb": qmod.CHANGE_B},
            PR_QUEUE_STATE_FILE=str(state_file),
            PR_QUEUE_UNREADABLE_TICKS="3",
            PR_QUEUE_NOTIFY="1",
        )
        assert len(qmod._notices(calls)) == 1 and "across 3 consecutive checks" in qmod._notices(calls)[0]
        assert "unreadable across 3 ticks" in out

        # Tick 4 (already locked out): MUST NOT re-invoke the verifier, while retrying deduplicated notice!
        before_inv = len(invocations_file.read_text().splitlines())
        calls, out = qmod._run(
            tmp_path / "t2_locked_out",
            [qmod._pr(1, head="bbb")],
            timelines={1: tl_github},
            compares={"bbb": qmod.CHANGE_B},
            PR_QUEUE_STATE_FILE=str(state_file),
            PR_QUEUE_UNREADABLE_TICKS="3",
            PR_QUEUE_NOTIFY="1",
        )
        assert len(invocations_file.read_text().splitlines()) == before_inv
        assert "previously failed across 3 ticks" in out
        assert len(qmod._notices(calls)) == 1
        (tmp_path / "crash_pairs").unlink()
        (state_file.parent / "approvals.unreadable").unlink(missing_ok=True)

        # 2a-budget. Per-tick proof budget: PR #1 spends 2s of a 2s tick budget; PR #2 defers WITHOUT
        # invoking verifier or recording a strike against PR #2!
        tl_p2 = qmod._timeline(labelled_min_ago=9, pushed_min_ago=20)
        qmod._run(
            tmp_path / "t2_budget_pin2",
            [qmod._pr(2, head="p2a")],
            timelines={2: tl_p2},
            compares={"p2a": qmod.CHANGE_A},
            PR_QUEUE_STATE_FILE=str(state_file),
        )
        (tmp_path / "slow_pairs").write_text("aaa bbb\n")
        budget_obs = tmp_path / "t2_budget_defer" / "obs.jsonl"
        before_inv = len(invocations_file.read_text().splitlines())
        calls, out = qmod._run(
            tmp_path / "t2_budget_defer",
            [qmod._pr(1, head="bbb"), qmod._pr(2, head="p2b")],
            timelines={1: tl_github, 2: tl_p2},
            compares={"bbb": qmod.CHANGE_B, "p2b": qmod.CHANGE_B},
            PR_QUEUE_STATE_FILE=str(state_file),
            PR_QUEUE_OBSERVATIONS_FILE=str(budget_obs),
            PR_QUEUE_MERGE_PROOF_TIMEOUT_SEC="2",
            PR_QUEUE_MERGE_PROOF_TICK_BUDGET_SEC="2",
        )
        assert calls == []
        assert len(invocations_file.read_text().splitlines()) == before_inv + 1
        assert "#2 clean base merge verification deferred: per-tick proof budget (2s) exhausted" in out
        unr_text = (state_file.parent / "approvals.unreadable").read_text()
        assert "queue-merge-proof-1" in unr_text and "queue-merge-proof-2" not in unr_text
        _tick, obs_rows = qmod._read_obs(budget_obs)
        assert any(r["pr_number"] == 2 and r["category"] == "automation_broken" and r["reason_key"] == "diff-unreadable" for r in obs_rows)
        (tmp_path / "slow_pairs").unlink()
        (state_file.parent / "approvals.unreadable").unlink(missing_ok=True)

        # 2a-policy. Unreadable review policy (auth_state="unreadable"): a verifier exit 1
        # degrades to transient exit 2 — defers without posting a permanent notice, caching negative,
        # OR recording strikes against the PR!
        calls, out = qmod._run(
            tmp_path / "t2_unreadable_policy",
            [qmod._pr(1, head="bbb")],
            timelines={1: tl_github},
            compares={"bbb": qmod.CHANGE_B},
            PR_QUEUE_STATE_FILE=str(state_file),
            PR_QUEUE_REVIEW_POLICY=str(tmp_path / "missing-review-policy.json"),
            PR_QUEUE_NOTIFY="1",
        )
        assert calls == []
        assert "temporarily unreadable (review policy unreadable)" in out
        assert not (state_file.parent / "approvals.merge-proof-neg").exists()
        assert not (state_file.parent / "approvals.unreadable").exists()

        # 2b. Without proof: rejected as `changed` (and cached in negative cache).
        calls, out = qmod._run(
            tmp_path / "t2_refused",
            [qmod._pr(1, head="bbb")],
            timelines={1: tl_github},
            compares={"bbb": qmod.CHANGE_B},
            PR_QUEUE_STATE_FILE=str(state_file),
        )
        assert calls == []
        assert "changed since its approval at aaa" in out
        neg_file = state_file.parent / "approvals.merge-proof-neg"
        assert neg_file.exists() and "aaa bbb" in neg_file.read_text()

        # Changing proof settings (e.g., PR_QUEUE_CLEAN_MERGE_MAX_HOPS=9) invalidates the old negative cache
        # entry and re-invokes the verifier!
        allow_file.write_text("aaa bbb\n")
        calls, out = qmod._run(
            tmp_path / "t2_config_invalidates_neg",
            [qmod._pr(1, head="bbb")],
            timelines={1: tl_github},
            compares={"bbb": qmod.CHANGE_B},
            PR_QUEUE_STATE_FILE=str(state_file),
            PR_QUEUE_CLEAN_MERGE_MAX_HOPS="9",
        )
        assert calls == [qmod._arm(1, "bbb")]
        assert "clean base merge from aaa to bbb verified; carrying approval forward" in out

        # Reset pin back to `aaa` and clear negative cache to verify default-hops carry-forward cleanly too.
        state_file.write_text("\n".join(line for line in state_file.read_text().splitlines() if " bbb " not in line) + "\n")
        neg_file.unlink()
        calls, out = qmod._run(
            tmp_path / "t2_proven",
            [qmod._pr(1, head="bbb")],
            timelines={1: tl_github},
            compares={"bbb": qmod.CHANGE_B},
            PR_QUEUE_STATE_FILE=str(state_file),
        )
        assert calls == [qmod._arm(1, "bbb")]
        assert "clean base merge from aaa to bbb verified; carrying approval forward" in out
        assert "clean_merge" in state_file.read_text()

        # 3. Agent-pushed clean `git merge origin/master` (non-GitHub committer dated AFTER label!):
        # Reuse the exact approval label event timestamp from tl_github while adding an agent commit after it.
        tl_agent_merge = [
            *tl_github,
            {"event": "committed", "committer": {"name": "alice", "date": qmod._iso(2)}, "message": "Merge origin/master"},
        ]
        allow_file.write_text("aaa bbb\nbbb ccc\n")
        calls, out = qmod._run(
            tmp_path / "t3_agent_clean",
            [qmod._pr(1, head="ccc", state="BEHIND")],
            timelines={1: tl_agent_merge},
            compares={"ccc": qmod.CHANGE_A},
            PR_QUEUE_STATE_FILE=str(state_file),
        )
        assert calls == ["api -X PUT repos/o/r/pulls/1/update-branch -f expected_head_sha=ccc"]
        assert "stale-push" not in out

        # Tick 3b (same head `ccc` on next tick, pushed_at STILL > labelled_at): stays approved
        # because the pin carries explicit `clean_merge` provenance, even with allow_file cleared!
        allow_file.write_text("")
        calls, out = qmod._run(
            tmp_path / "t3_agent_next_tick",
            [qmod._pr(1, head="ccc")],
            timelines={1: tl_agent_merge},
            compares={"ccc": qmod.CHANGE_A},
            PR_QUEUE_STATE_FILE=str(state_file),
        )
        assert calls == [qmod._arm(1, "ccc")]

        # Tick 3c: agent pushes an unverified code commit `ddd` on top of `ccc` -> rejected as stale-push!
        calls, out = qmod._run(
            tmp_path / "t3_agent_real_commit",
            [qmod._pr(1, head="ddd")],
            timelines={1: tl_agent_merge},
            compares={"ddd": qmod.CHANGE_B},
            PR_QUEUE_STATE_FILE=str(state_file),
        )
        assert calls == []
        assert "after its approval" in out

        # 4. Step 0 declared draft (`ready-when-validated`): carries declaration across proven clean base merge.
        decl_state = tmp_path / "t4_declared" / "state" / "approvals"
        tl_decl = qmod._declaration(declared_min_ago=10, pushed_min_ago=20)
        pending = [qmod._check("test", "", status="IN_PROGRESS")]
        calls, _ = qmod._run(
            tmp_path / "t4_declared",
            [qmod._declared(1, head="aaa", checks=pending)],
            timelines={1: tl_decl},
            compares={"aaa": qmod.CHANGE_A},
            PR_QUEUE_STATE_FILE=str(decl_state),
        )
        assert calls == []
        allow_file.write_text("aaa bbb\n")
        tl_decl_agent = [
            *tl_decl,
            {"event": "committed", "committer": {"name": "alice", "date": qmod._iso(2)}, "message": "Merge origin/master"},
        ]
        calls, out = qmod._run(
            tmp_path / "t4_declared_next",
            [qmod._declared(1, head="bbb")],
            timelines={1: tl_decl_agent},
            compares={"bbb": qmod.CHANGE_B},
            PR_QUEUE_STATE_FILE=str(decl_state),
        )
        assert calls == qmod.PROMOTE
        assert "carrying declaration forward" in out

        # 5. Step 1 armed PR (`still_approved`): stays armed across proven clean base merge with shifted diff.
        allow_file.write_text("ccc eee\n")
        (state_file.parent / "approvals.arms").write_text(f"1 {qmod._iso(5)} default\n")
        calls, _ = qmod._run(
            tmp_path / "t5_armed",
            [qmod._pr(1, head="eee", armed_min_ago=5)],
            timelines={1: tl_github},
            compares={"eee": qmod.CHANGE_B},
            PR_QUEUE_STATE_FILE=str(state_file),
        )
        assert calls == []

        # 5a-transient. Armed PR hits transient verifier error (exit 2): disarms fail-closed AND holds slot
        # so PR #2 cannot jump the queue on the same tick!
        (tmp_path / "transient_pairs").write_text("eee trn\n")
        tl2 = qmod._timeline(labelled_min_ago=8, pushed_min_ago=20)
        calls, out = qmod._run(
            tmp_path / "t5_armed_transient",
            [qmod._pr(1, head="trn", armed_min_ago=5), qmod._pr(2)],
            timelines={1: tl_agent_merge, 2: tl2},
            compares={"trn": qmod.CHANGE_B},
            PR_QUEUE_STATE_FILE=str(state_file),
        )
        assert calls == ["pr merge 1 -R o/r --disable-auto"]
        assert "approval check could not run" in out
        (tmp_path / "transient_pairs").unlink()

        # 5b. Fail-closed loophole regression: armed PR receives post-label non-merge push `fff`
        # with IDENTICAL diff fingerprint (CHANGE_B) -> still_approved MUST disarm without pinning `fff`,
        # and subsequent Step 2 MUST reject `fff` as stale-push!
        allow_file.write_text("")
        calls, out = qmod._run(
            tmp_path / "t5_armed_sneaky_push",
            [qmod._pr(1, head="fff", armed_min_ago=5)],
            timelines={1: tl_agent_merge},
            compares={"fff": qmod.CHANGE_B},
            PR_QUEUE_STATE_FILE=str(state_file),
        )
        assert calls == ["pr merge 1 -R o/r --disable-auto"]
        assert "fff" not in state_file.read_text()

        calls, out = qmod._run(
            tmp_path / "t5_step2_after_disarm",
            [qmod._pr(1, head="fff")],
            timelines={1: tl_agent_merge},
            compares={"fff": qmod.CHANGE_B},
            PR_QUEUE_STATE_FILE=str(state_file),
        )
        assert calls == []
        assert "after its approval" in out

        # 6. DRY_RUN=1 mutates neither GitHub nor state/neg-cache files.
        before_state = state_file.read_text()
        before_neg = neg_file.read_text() if neg_file.exists() else None
        calls, _ = qmod._run(
            tmp_path / "t6_dry_run",
            [qmod._pr(1, head="ggg")],
            timelines={1: tl_github},
            compares={"ggg": qmod.CHANGE_A},
            PR_QUEUE_STATE_FILE=str(state_file),
            PR_QUEUE_DRY_RUN="1",
        )
        assert calls == []
        assert state_file.read_text() == before_state
        after_neg = neg_file.read_text() if neg_file.exists() else None
        assert after_neg == before_neg
    finally:
        qmod.SCRIPT = old_script
