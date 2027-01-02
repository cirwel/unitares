#!/usr/bin/env python3
"""Freeze the public PR-metadata archive the cross-vendor review study reads.

Section 4.2 of docs/proposals/registered/cross-vendor-review-study-v0.md asks
for "a local export of public PR metadata keyed by repository, PR number, and
landing SHA", read by ``run_cross_review_study.py screen --pr-archive A``.

This script is mechanical: it enumerates the runner's own frame
(``screening.enumerate_frame``), so every row is keyed on the frame's landing
for that PR, and copies the public fields of each PR in Section 12's archive
row contract. It filters nothing and makes no selection. A PR whose metadata
cannot be fetched gets no row and is listed in ``export-manifest.json``; a PR
whose unified diff cannot be fetched gets ``patch_locator: null`` and is
listed there too. It reads GitHub through ``unitares-github --read-only``.

Output layout (``A``): ``rows.jsonl``, ``inventory.json``, ``patches/<pr>.diff``
and ``export-manifest.json``.
"""
from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.eval.cross_review_study import screening  # noqa: E402
from scripts.eval.cross_review_study.core import REPO_SLUG, SNAPSHOT  # noqa: E402

GH = ["unitares-github", "--read-only", "--repo", REPO_SLUG, "gh"]
TRAILER_RE = re.compile(r"^[A-Za-z][A-Za-z0-9-]*(?: [A-Za-z0-9-]+)*:")
BATCH = 20

AUTHOR_FIELDS = "pageInfo { hasNextPage endCursor } nodes { email user { login } }"
COMMIT_FIELDS = """pageInfo { hasNextPage endCursor }
  nodes { commit { oid message authors(first: 10) { """ + AUTHOR_FIELDS + """ } } }"""
PR_FIELDS = """
  number title body headRefName headRefOid baseRefOid
  author { login }
  commits(first: 100) { """ + COMMIT_FIELDS + """ }
"""


def trailer_lines(message: str) -> list[str]:
    """Lines of the final paragraph when every line there is a ``Key: value`` trailer."""
    lines = message.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    while lines and not lines[-1].strip(" \t"):
        lines.pop()
    start = len(lines)
    while start and lines[start - 1].strip(" \t"):
        start -= 1
    if not start:
        return []
    last = lines[start:]
    return last if last and all(TRAILER_RE.match(line) for line in last) else []


def _repository(fields: str) -> dict:
    owner, name = REPO_SLUG.split("/")
    query = f'query {{ repository(owner: "{owner}", name: "{name}") {{ {fields} }} }}'
    out = subprocess.run(GH + ["api", "graphql", "-f", f"query={query}"],
                         capture_output=True, text=True, timeout=180)
    # gh can exit nonzero with complete sibling nodes when an issue number
    # fails pullRequest lookup. Only tolerate NOT_FOUND on a null batch alias.
    if out.returncode and not out.stdout.strip():
        raise RuntimeError(out.stderr.strip()[:500])
    response = json.loads(out.stdout)
    errors = response.get("errors") or []
    repo = (response.get("data") or {}).get("repository")
    if not isinstance(repo, dict) or (out.returncode and not errors):
        raise RuntimeError("incomplete GraphQL response")
    for error in errors:
        path = error.get("path") or []
        if not (error.get("type") == "NOT_FOUND" and len(path) == 2 and path[0] == "repository"
                and re.fullmatch(r"p[0-9]+", path[1]) and repo.get(path[1]) is None):
            raise RuntimeError("incomplete GraphQL response")
    return repo


def fetch_batch(numbers: list[int]) -> dict[int, dict]:
    repo = _repository(" ".join(f"p{n}: pullRequest(number: {n}) {{{PR_FIELDS}}}" for n in numbers))
    return {n: repo[f"p{n}"] for n in numbers if repo.get(f"p{n}")}


def complete_metadata(number: int, node: dict) -> None:
    """Read both connections to exhaustion, refusing partial or non-advancing pages."""
    def extend(connection, fetch):
        seen = set()
        while connection["pageInfo"]["hasNextPage"]:
            cursor = connection["pageInfo"]["endCursor"]
            if not cursor or cursor in seen:
                raise RuntimeError("missing or repeated pagination cursor")
            seen.add(cursor)
            page = fetch(json.dumps(cursor))
            connection["nodes"].extend(page["nodes"])
            connection["pageInfo"] = page["pageInfo"]

    def commits(after):
        pr = _repository(f"pullRequest(number:{number}) {{ headRefOid commits(first:100,after:{after}) "
                         f"{{ {COMMIT_FIELDS} }} }}")["pullRequest"]
        if pr["headRefOid"] != node["headRefOid"]:
            raise RuntimeError("PR head changed during pagination")
        return pr["commits"]

    extend(node["commits"], commits)
    for item in node["commits"]["nodes"]:
        commit = item["commit"]
        oid = json.dumps(commit["oid"])
        extend(commit["authors"], lambda after: _repository(
            f"object(oid:{oid}) {{ ... on Commit {{ authors(first:100,after:{after}) "
            f"{{ {AUTHOR_FIELDS} }} }} }}")["object"]["authors"])


def fetch_diff(number: int) -> bytes | None:
    try:
        out = subprocess.run(GH + ["api", f"repos/{REPO_SLUG}/pulls/{number}",
                                   "-H", "Accept: application/vnd.github.diff"],
                             capture_output=True, timeout=180)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout if out.returncode == 0 and out.stdout else None


def row_for(pr: int, landing: str, node: dict, locator: str | None) -> dict:
    trailers: list[str] = []
    logins: set[str] = set()
    emails: set[str] = set()
    if node.get("author") and node["author"].get("login"):
        logins.add(node["author"]["login"])
    for commit_node in node["commits"]["nodes"]:
        commit = commit_node["commit"]
        trailers.extend(trailer_lines(commit["message"]))
        for author in commit["authors"]["nodes"]:
            if author.get("email"):
                emails.add(author["email"])
            if author.get("user") and author["user"].get("login"):
                logins.add(author["user"]["login"])
    return {
        "repo": REPO_SLUG, "pr": pr, "landing": landing,
        "title": node.get("title"), "body": node.get("body"),
        "head_branch": node.get("headRefName"), "head_oid": node.get("headRefOid"),
        "base_oid": node.get("baseRefOid"), "commit_trailers": trailers,
        "author_logins": sorted(logins), "author_emails": sorted(emails),
        "patch_locator": locator,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--repo", default=str(ROOT), help="local clone holding the snapshot")
    parser.add_argument("--out", required=True, help="archive directory A (must not exist)")
    parser.add_argument("--no-patches", action="store_true", help="write patch_locator null for every row")
    parser.add_argument("--workers", type=int, default=6)
    args = parser.parse_args()

    out = Path(args.out)
    if out.exists():
        print(f"refusing: {out} exists", file=sys.stderr)
        return 2
    frame = screening.enumerate_frame(args.repo, SNAPSHOT)
    landings: dict[int, str] = {}
    for landing in frame.numbered:
        landings.setdefault(landing.pr, landing.sha)
    numbers = sorted(landings)

    nodes: dict[int, dict] = {}
    failed_meta: dict[int, str] = {}
    for i in range(0, len(numbers), BATCH):
        batch = numbers[i:i + BATCH]
        try:
            nodes.update(fetch_batch(batch))
        except Exception as exc:  # recorded, never silently dropped
            for n in batch:
                failed_meta[n] = f"graphql:{exc}"[:300]
    for n in numbers:
        if n in nodes:
            try:
                complete_metadata(n, nodes[n])
            except (RuntimeError, KeyError, TypeError, ValueError, OSError, subprocess.TimeoutExpired) as exc:
                failed_meta[n] = f"pagination:{exc}"[:300]
                del nodes[n]
        if n not in nodes and n not in failed_meta:
            failed_meta[n] = "not returned by GitHub"

    out.mkdir(parents=True, mode=0o700)
    (out / "patches").mkdir(mode=0o700)
    inventory: dict[str, dict] = {}
    failed_patch: dict[int, str] = {}
    diffs: dict[int, bytes | None] = {}
    if not args.no_patches:
        with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
            for n, data in zip(sorted(nodes), pool.map(fetch_diff, sorted(nodes))):
                diffs[n] = data
    rows = []
    for n in sorted(nodes):
        locator = None
        data = diffs.get(n)
        if not args.no_patches:
            if data:
                locator = f"patches/{n}.diff"
                (out / locator).write_bytes(data)
                inventory[locator] = {"path": locator, "bytes": len(data),
                                      "sha256": hashlib.sha256(data).hexdigest()}
            else:
                failed_patch[n] = "diff not available"
        rows.append(row_for(n, landings[n], nodes[n], locator))

    with open(out / "rows.jsonl", "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
    (out / "inventory.json").write_text(json.dumps(inventory, indent=1, sort_keys=True) + "\n")
    manifest = {
        "exported_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "snapshot": SNAPSHOT, "repo": REPO_SLUG,
        "frame_numbered_prs": len(numbers), "rows": len(rows), "patches": len(inventory),
        "metadata_unavailable": {str(k): v for k, v in sorted(failed_meta.items())},
        "patch_unavailable": {str(k): v for k, v in sorted(failed_patch.items())},
        "patches_requested": not args.no_patches,
        "exporter": "scripts/eval/cross_review_pr_archive.py",
    }
    (out / "export-manifest.json").write_text(json.dumps(manifest, indent=1, sort_keys=True) + "\n")
    print(json.dumps({k: manifest[k] for k in ("frame_numbered_prs", "rows", "patches")}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
