#!/usr/bin/env python3
"""Stateless clean base-merge proof using GitHub REST API reads + local git merge-file.

Proves whether `head` is reachable from `pinned` by 1..max_hops consecutive
two-parent merge commits where every second parent is an ancestor of `base`,
with zero manual edits, zero conflict resolutions, and zero mode/type tampering.

Exit codes:
- 0: Clean base-merge chain proven.
- 1: Definitive refusal (non-merge commit, second parent not on base, truncated
  compare, conflict/tampering, forbidden sensitive-path 3-way overlap, etc.).
- 2: Transient API/tool error or wall-clock timeout (caller should defer without
  posting a permanent PR notice).

Design constraints:
- Uses only read-only `gh api` calls (runs under pr-babysitter.sh's shared
  read-only App session token without needing a local clone of the target repo).
- Never modifies git state or prints tokens.
- Fails closed on any ambiguity: non-merge commit, second parent not on `base`,
  >=300-file truncated compare, add/add or modify/delete or overlapping rename
  conflict, symlink/submodule/binary overlap, mode conflict, `git merge-file`
  conflict or byte mismatch, forbidden sensitive-path 3-way overlap, or API/tool error.
"""

from __future__ import annotations

import argparse
import base64
import fnmatch
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

MAX_COMPARE_FILES = 300
MAX_BLOB_BYTES = 2 * 1024 * 1024
REGULAR_FILE_MODES = frozenset({"100644", "100755"})
_SAFE_REF_RE = re.compile(r"^[A-Za-z0-9._/@^~+-]{1,256}$")
_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{4,64}$")


class ProofFailed(Exception):
    """Definitive fail-closed refusal (exit 1)."""


class TransientProofError(Exception):
    """Transient API, network, or timeout error (exit 2)."""


def _validate_ref(value: str, label: str) -> str:
    if not value or ".." in value or not _SAFE_REF_RE.fullmatch(value):
        raise ProofFailed(f"unsafe {label}: {value!r}")
    return value


class GitHubReader:
    def __init__(self, repo: str, *, deadline: float | None = None) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            raise ProofFailed(f"invalid repo: {repo!r}")
        self.repo = repo
        self.deadline = deadline
        self._full_tree_cache: dict[str, dict[str, dict[str, Any]] | None] = {}
        self._dir_tree_cache: dict[str, dict[str, dict[str, Any]]] = {}
        self._blob_cache: dict[str, bytes] = {}
        self._commit_cache: dict[str, dict[str, Any]] = {}

    def remaining_timeout(self, cap: float = 30.0) -> float:
        if self.deadline is None:
            return cap
        rem = self.deadline - time.monotonic()
        if rem <= 0:
            raise TransientProofError("merge proof exceeded wall-clock timeout")
        return min(cap, rem)

    def api_json(self, path: str) -> dict[str, Any]:
        timeout = self.remaining_timeout(30.0)
        try:
            proc = subprocess.run(
                ["gh", "api", path],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise TransientProofError(f"gh api {path} timed out") from exc
        except OSError as exc:
            raise TransientProofError(f"gh api {path} failed to launch: {exc}") from exc
        if proc.returncode != 0:
            raise TransientProofError(f"gh api {path} failed (exit {proc.returncode})")
        try:
            data = json.loads(proc.stdout)
        except json.JSONDecodeError as exc:
            raise TransientProofError(f"gh api {path} returned invalid JSON") from exc
        if not isinstance(data, dict):
            raise TransientProofError(f"gh api {path} returned non-object JSON")
        return data

    def commit(self, sha: str) -> dict[str, Any]:
        _validate_ref(sha, "commit")
        if sha not in self._commit_cache:
            self._commit_cache[sha] = self.api_json(f"repos/{self.repo}/commits/{quote(sha, safe='')}")
        return self._commit_cache[sha]

    def compare(self, base: str, head: str) -> dict[str, Any]:
        _validate_ref(base, "compare base")
        _validate_ref(head, "compare head")
        return self.api_json(
            f"repos/{self.repo}/compare/{quote(base, safe='/')}...{quote(head, safe='/')}"
        )

    def _load_full_tree(self, ref: str) -> dict[str, dict[str, Any]] | None:
        if ref not in self._full_tree_cache:
            data = self.api_json(f"repos/{self.repo}/git/trees/{quote(ref, safe='')}?recursive=1")
            if data.get("truncated") is True:
                self._full_tree_cache[ref] = None
            else:
                entries = data.get("tree")
                if not isinstance(entries, list):
                    raise ProofFailed(f"missing tree entries for {ref}")
                self._full_tree_cache[ref] = {
                    e["path"]: e
                    for e in entries
                    if isinstance(e, dict) and isinstance(e.get("path"), str)
                }
        return self._full_tree_cache[ref]

    def _load_tree_by_sha(self, tree_sha: str) -> dict[str, dict[str, Any]]:
        if not _HEX_SHA_RE.fullmatch(tree_sha):
            raise ProofFailed(f"invalid tree sha: {tree_sha!r}")
        if tree_sha not in self._dir_tree_cache:
            data = self.api_json(f"repos/{self.repo}/git/trees/{tree_sha}")
            if data.get("truncated") is True:
                raise ProofFailed(f"truncated directory tree {tree_sha}")
            entries = data.get("tree")
            if not isinstance(entries, list):
                raise ProofFailed(f"missing tree entries for {tree_sha}")
            self._dir_tree_cache[tree_sha] = {
                e["path"]: e
                for e in entries
                if isinstance(e, dict) and isinstance(e.get("path"), str)
            }
        return self._dir_tree_cache[tree_sha]

    def tree_entry(self, ref: str, file_path: str) -> dict[str, Any] | None:
        """Return `{mode, type, sha}` for `file_path` at `ref`, or None if absent."""
        _validate_ref(ref, "tree ref")
        full = self._load_full_tree(ref)
        if full is not None:
            return full.get(file_path)
        # Truncated recursive tree fallback: walk tree SHAs from the commit's root tree.
        root_tree = ((self.commit(ref).get("commit") or {}).get("tree") or {}).get("sha")
        if not isinstance(root_tree, str) or not root_tree:
            raise ProofFailed(f"missing root tree sha for {ref}")
        parts = [p for p in file_path.split("/") if p]
        if not parts:
            raise ProofFailed(f"invalid file path: {file_path!r}")
        cur_sha = root_tree
        for part in parts[:-1]:
            entries = self._load_tree_by_sha(cur_sha)
            ent = entries.get(part)
            if ent is None:
                return None
            if ent.get("type") != "tree" or not isinstance(ent.get("sha"), str):
                return None
            cur_sha = ent["sha"]
        return self._load_tree_by_sha(cur_sha).get(parts[-1])

    def blob_bytes(self, sha: str) -> bytes:
        if not _HEX_SHA_RE.fullmatch(sha):
            raise ProofFailed(f"invalid blob sha: {sha!r}")
        if sha not in self._blob_cache:
            data = self.api_json(f"repos/{self.repo}/git/blobs/{sha}")
            size = data.get("size")
            if type(size) is not int or size < 0 or size > MAX_BLOB_BYTES:
                raise ProofFailed(f"blob {sha} exceeds size limit or missing size")
            if data.get("encoding") != "base64" or not isinstance(data.get("content"), str):
                raise ProofFailed(f"blob {sha} not base64 encoded")
            try:
                raw = base64.b64decode(data["content"])
            except ValueError as exc:
                raise ProofFailed(f"blob {sha} base64 decode failed") from exc
            if len(raw) > MAX_BLOB_BYTES:
                raise ProofFailed(f"decoded blob {sha} exceeds size limit")
            self._blob_cache[sha] = raw
        return self._blob_cache[sha]


def _extract_files(cmp_obj: dict[str, Any], label: str) -> dict[str, dict[str, Any]]:
    files = cmp_obj.get("files")
    if not isinstance(files, list) or len(files) >= MAX_COMPARE_FILES:
        raise ProofFailed(f"{label} file list missing or truncated (>={MAX_COMPARE_FILES})")
    out: dict[str, dict[str, Any]] = {}
    for entry in files:
        if not isinstance(entry, dict):
            raise ProofFailed(f"{label} malformed file entry")
        filename = entry.get("filename")
        status = entry.get("status")
        if not isinstance(filename, str) or not filename or not isinstance(status, str):
            raise ProofFailed(f"{label} missing filename/status")
        if status == "renamed":
            prev = entry.get("previous_filename")
            sha = entry.get("sha")
            if not isinstance(prev, str) or not prev or not isinstance(sha, str) or not sha:
                raise ProofFailed(f"{label} malformed rename for {filename}")
            if prev in out or filename in out:
                raise ProofFailed(f"{label} duplicate path in rename {prev} -> {filename}")
            out[prev] = {"kind": "removed", "sha": None, "renamed": True, "changes": entry.get("changes")}
            out[filename] = {"kind": "present", "sha": sha, "renamed": True, "changes": entry.get("changes")}
        elif status == "removed":
            if filename in out:
                raise ProofFailed(f"{label} duplicate path {filename}")
            out[filename] = {"kind": "removed", "sha": None, "renamed": False, "changes": entry.get("changes")}
        elif status in ("added", "modified", "copied", "changed"):
            sha = entry.get("sha")
            if not isinstance(sha, str) or not sha:
                raise ProofFailed(f"{label} missing blob sha for {filename}")
            if filename in out:
                raise ProofFailed(f"{label} duplicate path {filename}")
            out[filename] = {"kind": "present", "sha": sha, "renamed": False, "changes": entry.get("changes")}
        else:
            raise ProofFailed(f"{label} unsupported status {status!r} for {filename}")
    return out


def _expected_merged_mode(mode_mb: str | None, mode_p: str, mode_b: str) -> str:
    if mode_p not in REGULAR_FILE_MODES or mode_b not in REGULAR_FILE_MODES:
        raise ProofFailed(f"non-regular file mode in overlap: p={mode_p} b={mode_b}")
    if mode_mb is not None and mode_mb not in REGULAR_FILE_MODES:
        raise ProofFailed(f"non-regular base mode in overlap: mb={mode_mb}")
    if mode_p == mode_b:
        return mode_p
    if mode_mb is not None and mode_p == mode_mb:
        return mode_b
    if mode_mb is not None and mode_b == mode_mb:
        return mode_p
    raise ProofFailed(f"mode conflict: mb={mode_mb} p={mode_p} b={mode_b}")


def _git_merge_file_matches(
    ours: bytes,
    base: bytes,
    theirs: bytes,
    expected: bytes,
    *,
    timeout: float = 15.0,
) -> None:
    """Verify `expected` matches clean `git merge-file` output under histogram (ort) or Myers."""
    with tempfile.TemporaryDirectory(prefix="unitares-merge-proof-") as td:
        p_ours = Path(td) / "ours"
        p_base = Path(td) / "base"
        p_theirs = Path(td) / "theirs"
        p_ours.write_bytes(ours)
        p_base.write_bytes(base)
        p_theirs.write_bytes(theirs)
        env = dict(os.environ)
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        env["GIT_CONFIG_GLOBAL"] = "/dev/null"

        last_rc: int | None = None
        saw_clean = False
        for extra in (("--diff-algorithm=histogram",), ()):
            try:
                proc = subprocess.run(
                    ["git", "merge-file", "-p", *extra, str(p_ours), str(p_base), str(p_theirs)],
                    cwd=td,
                    env=env,
                    capture_output=True,
                    timeout=timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired as exc:
                raise TransientProofError("git merge-file timed out") from exc
            except OSError as exc:
                raise TransientProofError(f"git merge-file failed to launch: {exc}") from exc
            if proc.returncode == 0:
                saw_clean = True
                if proc.stdout == expected:
                    return
            else:
                last_rc = proc.returncode
        if saw_clean:
            raise ProofFailed("merged content differs from clean git merge-file output")
        raise ProofFailed(f"git merge-file did not merge cleanly (exit {last_rc})")


def _matches_any_glob(path: str, globs: tuple[str, ...]) -> bool:
    return any(fnmatch.fnmatchcase(path, g) for g in globs)


def _verify_single_merge(
    reader: GitHubReader,
    base: str,
    merge_sha: str,
    forbid_overlap_globs: tuple[str, ...] = (),
) -> str:
    """Verify `merge_sha` is a clean auto-merge of `parents[0]` with `parents[1]` on `base`.

    Returns `parents[0]` (the PR-side parent) when proven.
    """
    commit = reader.commit(merge_sha)
    if commit.get("sha") != merge_sha:
        raise ProofFailed(f"commit sha mismatch for {merge_sha}")
    parents = commit.get("parents")
    if not isinstance(parents, list) or len(parents) != 2:
        raise ProofFailed(f"{merge_sha} is not a two-parent merge")
    pr_parent = parents[0].get("sha") if isinstance(parents[0], dict) else None
    base_parent = parents[1].get("sha") if isinstance(parents[1], dict) else None
    if not isinstance(pr_parent, str) or not isinstance(base_parent, str) or not pr_parent or not base_parent:
        raise ProofFailed(f"{merge_sha} has unreadable parents")
    if pr_parent == base_parent:
        raise ProofFailed(f"{merge_sha} has identical parents")

    # Prove base_parent is on `base`'s history.
    anc = reader.compare(base_parent, base)
    anc_mb = (anc.get("merge_base_commit") or {}).get("sha")
    if (
        anc.get("status") not in ("ahead", "identical")
        or anc.get("behind_by") != 0
        or anc_mb != base_parent
    ):
        raise ProofFailed(
            f"second parent {base_parent} is not an ancestor of {base} "
            f"(status={anc.get('status')}, behind_by={anc.get('behind_by')}, mb={anc_mb})"
        )

    cmp_pm = reader.compare(pr_parent, merge_sha)
    mb_pm = (cmp_pm.get("merge_base_commit") or {}).get("sha")
    if mb_pm != pr_parent:
        raise ProofFailed(f"unexpected merge_base for P..M: {mb_pm} != {pr_parent}")

    cmp_pb = reader.compare(pr_parent, base_parent)
    mb = (cmp_pb.get("merge_base_commit") or {}).get("sha")
    if not isinstance(mb, str) or not mb:
        raise ProofFailed("missing merge_base for P...B")

    cmp_bp = reader.compare(base_parent, pr_parent)
    mb_bp = (cmp_bp.get("merge_base_commit") or {}).get("sha")
    if mb_bp != mb:
        raise ProofFailed(f"asymmetric merge_base: {mb_bp} != {mb}")

    map_pm = _extract_files(cmp_pm, "compare(P..M)")
    map_b = _extract_files(cmp_pb, "compare(P...B)")
    map_p = _extract_files(cmp_bp, "compare(B...P)")

    # No-op base merge (base_parent already ancestor of pr_parent): tree must match verbatim.
    if not map_b:
        if map_pm:
            raise ProofFailed("no-op base merge modified files")
        m_tree = ((commit.get("commit") or {}).get("tree") or {}).get("sha")
        p_tree = ((reader.commit(pr_parent).get("commit") or {}).get("tree") or {}).get("sha")
        if not m_tree or m_tree != p_tree:
            raise ProofFailed("no-op base merge changed tree sha")
        return pr_parent

    # Rule A: M may never touch a path that B did not change since MB.
    extra = set(map_pm) - set(map_b)
    if extra:
        raise ProofFailed(f"merge touched non-base paths: {sorted(extra)[:5]}")

    overlap = set(map_b) & set(map_p)
    # Fail closed on any rename involving an overlapping path.
    for path in overlap:
        if map_b[path]["renamed"] or map_p[path]["renamed"] or (path in map_pm and map_pm[path]["renamed"]):
            raise ProofFailed(f"overlapping rename on {path}")

    # Rule B: Paths changed only on base (B \ P) must match B in M verbatim (blob, mode, type).
    for path in sorted(set(map_b) - overlap):
        ent_b = map_b[path]
        ent_pm = map_pm.get(path)
        if ent_pm is None:
            raise ProofFailed(f"base change to {path} missing from merge")
        if ent_b["kind"] == "removed":
            if ent_pm["kind"] != "removed":
                raise ProofFailed(f"base deletion of {path} not preserved in merge")
        else:
            if ent_pm["kind"] != "present" or ent_pm["sha"] != ent_b["sha"]:
                raise ProofFailed(f"base change to {path} blob mismatch in merge")
            t_m = reader.tree_entry(merge_sha, path)
            t_b = reader.tree_entry(base_parent, path)
            if (
                not t_m
                or not t_b
                or t_m.get("mode") != t_b.get("mode")
                or t_m.get("type") != t_b.get("type")
                or t_m.get("sha") != t_b.get("sha")
            ):
                raise ProofFailed(f"mode/type mismatch on base path {path}")

    # Rule C: Paths touched by both P and B.
    for path in sorted(overlap):
        ent_p = map_p[path]
        ent_b = map_b[path]
        ent_pm = map_pm.get(path)

        if ent_p["kind"] == "removed" and ent_b["kind"] == "removed":
            if ent_pm is not None:
                raise ProofFailed(f"both-deleted path {path} reappeared in merge")
            continue

        if ent_p["kind"] != ent_b["kind"]:
            raise ProofFailed(f"modify/delete conflict on {path}")

        t_p = reader.tree_entry(pr_parent, path)
        t_b = reader.tree_entry(base_parent, path)
        if not t_p or not t_b:
            raise ProofFailed(f"missing tree entry for overlapping path {path}")
        if t_p.get("type") != "blob" or t_b.get("type") != "blob":
            raise ProofFailed(f"non-blob overlap on {path}")
        if t_p.get("sha") != ent_p["sha"] or t_b.get("sha") != ent_b["sha"]:
            raise ProofFailed(f"tree/compare blob sha disagreement on {path}")

        if ent_p["sha"] == ent_b["sha"] and t_p.get("mode") == t_b.get("mode"):
            # Identical content and mode on both sides (e.g. stacked parent already
            # landed): clean merge leaves P's entry untouched, so path must not differ
            # in compare(P..M).
            if ent_pm is not None:
                raise ProofFailed(f"convergent overlap {path} changed in merge")
            continue

        # Distinct content or mode on a protected file: refuse clean-merge proof
        # carry-forward on that file so a fresh owner approval covers the overlap.
        if forbid_overlap_globs and _matches_any_glob(path, forbid_overlap_globs):
            raise ProofFailed(f"overlapping merge on protected path {path}")

        t_mb = reader.tree_entry(mb, path)
        t_m = reader.tree_entry(merge_sha, path)
        if not t_m:
            raise ProofFailed(f"missing merged tree entry for overlapping path {path}")
        if t_m.get("type") != "blob" or (t_mb is not None and t_mb.get("type") != "blob"):
            raise ProofFailed(f"non-blob overlap on {path}")
        if t_m.get("mode") not in REGULAR_FILE_MODES:
            raise ProofFailed(f"non-regular merged mode on {path}: {t_m.get('mode')}")

        expected_mode = _expected_merged_mode(
            t_mb.get("mode") if t_mb is not None else None,
            str(t_p.get("mode") or ""),
            str(t_b.get("mode") or ""),
        )
        if t_m.get("mode") != expected_mode:
            raise ProofFailed(f"overlapping mode mismatch on {path}: got {t_m.get('mode')}, expected {expected_mode}")

        if ent_p["sha"] == ent_b["sha"]:
            if t_m.get("sha") != ent_p["sha"]:
                raise ProofFailed(f"convergent overlap {path} changed blob in merge")
            continue

        # Distinct content on P and B: add/add is always a conflict in git merge-tree.
        if t_mb is None or not isinstance(t_mb.get("sha"), str):
            raise ProofFailed(f"add/add content conflict on {path}")

        ours = reader.blob_bytes(t_p["sha"])
        base_bytes = reader.blob_bytes(t_mb["sha"])
        theirs = reader.blob_bytes(t_b["sha"])
        merged_actual = reader.blob_bytes(t_m["sha"])
        if any(b"\x00" in buf for buf in (ours, base_bytes, theirs, merged_actual)):
            raise ProofFailed(f"binary file overlap on {path}")
        _git_merge_file_matches(
            ours,
            base_bytes,
            theirs,
            merged_actual,
            timeout=reader.remaining_timeout(15.0),
        )

    return pr_parent


def verify_chain(
    repo: str,
    base: str,
    pinned: str,
    head: str,
    max_hops: int = 8,
    *,
    timeout_sec: float = 45.0,
    forbid_overlap_globs: tuple[str, ...] = (),
) -> None:
    _validate_ref(base, "base")
    _validate_ref(pinned, "pinned")
    _validate_ref(head, "head")
    if pinned == head:
        raise ProofFailed("pinned and head are identical")
    if max_hops < 1:
        raise ProofFailed("max_hops must be >= 1")
    deadline = time.monotonic() + timeout_sec if timeout_sec > 0 else None
    reader = GitHubReader(repo, deadline=deadline)
    cur = head
    for _ in range(max_hops):
        cur = _verify_single_merge(reader, base, cur, forbid_overlap_globs=forbid_overlap_globs)
        if cur == pinned:
            return
    raise ProofFailed(f"did not reach pinned commit {pinned} within {max_hops} clean base merges")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify a clean base-merge chain between pinned and head.")
    parser.add_argument("--repo", required=True)
    parser.add_argument("--base", required=True)
    parser.add_argument("--pinned", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--max-hops", type=int, default=8)
    parser.add_argument("--timeout", type=float, default=45.0)
    parser.add_argument("--forbid-overlap-glob", action="append", default=[])
    args = parser.parse_args(argv)
    try:
        verify_chain(
            args.repo,
            args.base,
            args.pinned,
            args.head,
            max_hops=args.max_hops,
            timeout_sec=args.timeout,
            forbid_overlap_globs=tuple(g for g in args.forbid_overlap_glob if g),
        )
    except ProofFailed as exc:
        if os.environ.get("PR_QUEUE_MERGE_PROOF_VERBOSE") == "1":
            print(f"[merge-proof] refused: {exc}", file=sys.stderr)
        return 1
    except TransientProofError as exc:
        if os.environ.get("PR_QUEUE_MERGE_PROOF_VERBOSE") == "1":
            print(f"[merge-proof] transient: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        if os.environ.get("PR_QUEUE_MERGE_PROOF_VERBOSE") == "1":
            print(f"[merge-proof] error: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
