#!/usr/bin/env python3
"""Post-merge content check — did the branch's final push actually merge?

The loss mode (PR #1610, 2026-08-12, cause never conclusively diagnosed):
six commits were pushed, the PR merged green, and master contained five —
the final pushed commit was silently absent. The PR page, CI, and the
push all read as success; the loss surfaced weeks later via a live-server
probe.

This guard runs when a PR merges. It recovers the PR's latest actual
pushed tip from the repository event stream (PushEvents) and asks the
compare API whether the head GitHub merged contains that push. A
contradiction — the last push carries commits the merged head does not —
fails the run and files a ci-finding issue naming them. It covers the
stale-head variant of the #1610 mode; since the incident's cause was
never diagnosed, no claim is made to cover every variant.

A push that POSTDATES the merge is a different loss mode — the orphan
push — and is routed to the orphan-push-guard finding (same fingerprint,
so the two guards dedup into one issue). Because this workflow runs from
the BASE side of the PR, that routing also covers branches too old to
carry orphan-push-guard.yml themselves.

Branch reuse: one branch name can carry several PRs in sequence (#2384:
`claude/usage-limits-assessment-3l2p73` carried seven). The branch's newest
push is then often the final head of an EARLIER, already-merged PR, and
comparing the current PR's merged head against it reports a "dropped
push" that never belonged to this PR. So only pushes inside this PR's
lifetime count:

- a push at or after the PR was opened (PR_CREATED_AT), or
- an earlier push whose head commit is in the PR's own commit list (the
  usual push-then-open-PR sequence).

A push from before the PR opened cannot be this PR's lost final push:
GitHub sets the PR head from the branch tip when the PR opens, so such a
push is either in the PR or was replaced before the PR existed. Pushes
after opening are kept by timestamp alone, without consulting the commit
list, because the #1610 loss is exactly a push missing from what merged.
When PR_CREATED_AT is unavailable the guard falls back to the unfiltered
newest push, which can false-alarm on a reused branch but cannot miss.

Evidence honesty: the events feed is ordered by event id (ingestion),
which live data shows is NOT always strict created_at order — so the
newest push is chosen by created_at across all matches, not by array
position. The feed also lags (GitHub documents 30s–6h), and retains only
~300 events (≈1.6 days at 2026-08 traffic). A clean pass therefore
reports "no contradiction found", never "verified" — a lagging feed can
hide the final push. On a fast-forward branch, a stale entry from this
PR's own lifetime is an older push contained in the head, so lag alone
does not fabricate a false alarm. After a rebase/force-push, however, a
stale pre-rebase PushEvent is no longer an ancestor of the merged head
(`compare` returns `diverged`), which previously fired false-alarm
findings (#3588, #3672, #3800, #3876). When `compare` returns `diverged`,
the guard therefore checks the PR's timeline for a strictly later
pre-merge `head_ref_force_pushed` whose commit IS contained in the
merged head; if proven, the stale pre-rebase entry is reported as
DEGRADED ("content-unverified") rather than CONTENT MISSING. Any
ambiguity (timeline failure/truncation, unparseable timestamp, missing
commit_id, or an uncontained newest force-push) fails closed on
suppression and keeps the alarm. A stale entry from an earlier PR on the
same branch name is not contained either, which is why the lifetime
filter above exists. The weekly stranded-work audit remains the backstop.
Unverifiable cases report as DEGRADED — never as silence.

Env (set by .github/workflows/merge-content-check.yml):
  GITHUB_REPOSITORY  owner/name
  PR_NUMBER          the merged PR
  HEAD_BRANCH        the PR's head branch name
  HEAD_SHA           the head SHA GitHub merged (event payload)
  MERGED_AT          the merge timestamp (event payload)
  PR_CREATED_AT      when the PR was opened (event payload)
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from datetime import datetime, timedelta

from merge_loss_common import (
    degraded,
    file_or_comment_finding,
    fingerprint_marker,
    gh_json,
    summary,
)

GUARD = "merge-content-check"
EVENT_PAGES = 3  # 100 events/page; the API retains ~300 either way
PR_COMMIT_PAGES = 3  # the PR commits endpoint returns at most 250
TIMELINE_PAGES = 30  # safety cap; hitting it fails closed (no suppression)
# GitHub's PushEvent and PR timeline timestamps can skew by ~1–2s across
# endpoints; require a clear positive gap before trusting that a force-push
# strictly postdates `last_push` (e.g. a force-reset to ancestor C followed
# immediately by a normal push D that was dropped in a #1610 race).
FORCE_PUSH_SKEW_MARGIN = timedelta(seconds=10)
_SHA40 = re.compile(r"^[0-9a-fA-F]{40}$")

GhError = (subprocess.CalledProcessError, subprocess.TimeoutExpired, ValueError)


def _parse_ts(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None


def branch_pushes(repo: str, branch: str) -> list[tuple[str, str]]:
    """Every (created_at, head_sha) PushEvent for the branch in the event stream.

    Scans every retained page. Callers order by created_at, because the
    array's id ordering does not reliably track wall-clock order (verified
    live 2026-08-28 on this repo's own master PushEvents). Raises on API
    failure; an empty list means no PushEvent inside the retention window.
    """
    ref = f"refs/heads/{branch}"
    matches: list[tuple[str, str]] = []
    for page in range(1, EVENT_PAGES + 1):
        events = gh_json("api", f"repos/{repo}/events?per_page=100&page={page}")
        for event in events:
            if event.get("type") == "PushEvent" and event.get("payload", {}).get("ref") == ref:
                matches.append((event.get("created_at", ""), event["payload"]["head"]))
        if len(events) < 100:
            break
    return matches


def pr_commit_shas(repo: str, pr_number: str) -> set[str]:
    """SHAs of the PR's own commits (the API caps the list at 250). Raises on API failure."""
    shas: set[str] = set()
    for page in range(1, PR_COMMIT_PAGES + 1):
        commits = gh_json("api", f"repos/{repo}/pulls/{pr_number}/commits?per_page=100&page={page}")
        shas.update(c["sha"] for c in commits if c.get("sha"))
        if len(commits) < 100:
            break
    return shas


def lifetime_push(
    repo: str, pr_number: str, pushes: list[tuple[str, str]], opened_at: str
) -> tuple[tuple[str, str] | None, int, str | None]:
    """Pick the newest push that belongs to this PR's lifetime.

    Returns ((head, created_at) | None, ignored, error). `ignored` counts
    pushes from before the PR opened that are not among its commits:
    earlier PRs on a reused branch name, or heads replaced before opening.
    `error` is set when the commit list was needed but could not be read.
    """
    opened_ts = _parse_ts(opened_at)
    if opened_ts is None:
        created_at, head = max(pushes)
        return (head, created_at), 0, None

    in_lifetime = []
    before_open = []
    for created_at, head in pushes:
        ts = _parse_ts(created_at)
        if ts is not None and ts < opened_ts:
            before_open.append((created_at, head))
        else:
            # An unparseable timestamp stays a candidate: dropping it could
            # hide this PR's own final push.
            in_lifetime.append((created_at, head))
    if in_lifetime:
        created_at, head = max(in_lifetime)
        return (head, created_at), 0, None

    try:
        own = pr_commit_shas(repo, pr_number)
    except GhError as exc:
        return None, 0, type(exc).__name__
    owned = [(c, h) for c, h in before_open if h in own]
    ignored = len(before_open) - len(owned)
    if not owned:
        return None, ignored, None
    created_at, head = max(owned)
    return (head, created_at), ignored, None


def superseded_by_force_push(
    repo: str,
    pr_number: str,
    head_sha: str,
    last_push: str,
    pushed_at: str,
    merged_at: str,
) -> tuple[str, str] | None:
    """Return (fp_sha, fp_at) if a later pre-merge force-push superseded `last_push`.

    Called only when `compare/{head_sha}...{last_push}` returned `diverged`.
    Fails closed on every ambiguity so a genuine #1610 loss is never silenced:
    - requires timezone-aware `pushed_at` and `merged_at`,
    - reads the complete PR timeline (hitting TIMELINE_PAGES fails closed),
    - aborts if any `head_ref_force_pushed` event has an unparseable timestamp,
    - picks the newest `head_ref_force_pushed` across the full timeline by
      `(fp_ts, index)` BEFORE rejecting `fp_ts > merged_ts` or checking
      `commit_id` (so a newer merge-adjacent/post-merge, unmerged, or
      null-commit force-push cannot be skipped in favor of an earlier contained
      one),
    - reads until an empty page (`not events`, since redacted timeline items
      can shorten a non-final page below 100; hitting TIMELINE_PAGES fails
      closed),
    - requires `fp_ts - pushed_ts > FORCE_PUSH_SKEW_MARGIN` (10s, guarding
      against live-observed ±1–2s PushEvent/timeline clock skew not only on
      the same push but also when a force-reset to an ancestor is followed
      immediately by a dropped normal push) and `fp_ts <= merged_ts`,
    - requires a 40-hex `commit_id` distinct from `last_push` and containment
      of `commit_id` in `head_sha`.
    """
    pushed_ts = _parse_ts(pushed_at)
    merged_ts = _parse_ts(merged_at)
    if (
        pushed_ts is None
        or merged_ts is None
        or pushed_ts.tzinfo is None
        or merged_ts.tzinfo is None
    ):
        return None

    best: tuple[datetime, int, str, str | None] | None = None
    idx = 0
    try:
        for page in range(1, TIMELINE_PAGES + 1):
            events = gh_json(
                "api", f"repos/{repo}/issues/{pr_number}/timeline?per_page=100&page={page}"
            )
            if not isinstance(events, list):
                return None
            if not events:
                break
            for event in events:
                idx += 1
                if not isinstance(event, dict):
                    return None
                if event.get("event") != "head_ref_force_pushed":
                    continue
                created_at = event.get("created_at")
                fp_ts = _parse_ts(created_at if isinstance(created_at, str) else None)
                if fp_ts is None or fp_ts.tzinfo is None:
                    return None
                commit_id = event.get("commit_id")
                fp_sha = (
                    commit_id.lower()
                    if isinstance(commit_id, str) and _SHA40.fullmatch(commit_id)
                    else None
                )
                if best is None or (fp_ts, idx) > (best[0], best[1]):
                    best = (fp_ts, idx, created_at, fp_sha)
        else:
            return None
    except GhError:
        return None

    if best is None:
        return None
    fp_ts, _, fp_at, fp_sha = best
    if (
        fp_ts - pushed_ts <= FORCE_PUSH_SKEW_MARGIN
        or fp_ts > merged_ts
        or fp_sha is None
        or fp_sha == last_push.lower()
    ):
        return None

    if fp_sha == head_sha.lower():
        return fp_sha, fp_at

    try:
        fp_cmp = gh_json("api", f"repos/{repo}/compare/{head_sha}...{fp_sha}")
    except GhError:
        return None
    if isinstance(fp_cmp, dict) and fp_cmp.get("status") in ("identical", "behind"):
        return fp_sha, fp_at
    return None


def route_post_merge_push(repo: str, pr_number: str, branch: str, last_push: str, pushed_at: str) -> int:
    """A push AFTER the merge is the orphan mode, not a merge-content loss."""
    title = f"Orphan push: commits landed on `{branch}` after PR #{pr_number} merged"
    body = f"""PR #{pr_number} merged, and `{branch}` then received a LATER push
(`{last_push}` at {pushed_at}). Nothing will merge that branch again: the
post-merge commits will strand and the branch cleanup sweep will
eventually delete them.

Re-land onto a fresh branch off the default branch (cherry-pick the
post-merge commits) and open a fresh PR; do not keep pushing to the dead
branch. `python3 scripts/dev/stranded_work_audit.py --repo {repo}` classifies the exact
orphan set.

_Filed by merge-content-check.yml, routed to the orphan-push finding —
this also covers branches too old to carry orphan-push-guard.yml._"""
    try:
        file_or_comment_finding(repo, fingerprint_marker(f"orphan-push-guard {branch}"), title, body)
        filed = "filed/updated the orphan-push finding"
    except GhError as exc:
        filed = f"ISSUE FILING FAILED ({type(exc).__name__}) — the red X on this run is the only surface"
    print(f"::error::{GUARD}: `{branch}` was pushed AFTER PR #{pr_number} merged — orphan-push mode; {filed}")
    summary(
        f"**{GUARD}: POST-MERGE PUSH.** `{branch}` received `{last_push[:9]}` after PR "
        f"#{pr_number} merged — that work will strand ({filed})."
    )
    return 1


def main() -> int:
    repo = os.environ["GITHUB_REPOSITORY"]
    pr_number = os.environ["PR_NUMBER"]
    branch = os.environ["HEAD_BRANCH"]
    head_sha = os.environ["HEAD_SHA"]
    merged_at = os.environ.get("MERGED_AT", "")
    opened_at = os.environ.get("PR_CREATED_AT", "")

    try:
        pushes = branch_pushes(repo, branch)
    except GhError as exc:
        return degraded(GUARD, f"could not read the repo event stream ({type(exc).__name__}); merge of PR #{pr_number} is content-unverified")

    if not pushes:
        return degraded(GUARD, f"no PushEvent for `{branch}` inside the events window; merge of PR #{pr_number} is content-unverified")

    # A push after the merge is the orphan mode whichever PR it follows, so
    # route it before any lifetime filtering (it postdates the opening anyway).
    newest_at, newest_head = max(pushes)
    merged_ts = _parse_ts(merged_at)
    newest_ts = _parse_ts(newest_at)
    if merged_ts is not None and newest_ts is not None and newest_ts > merged_ts:
        return route_post_merge_push(repo, pr_number, branch, newest_head, newest_at)

    found, ignored, error = lifetime_push(repo, pr_number, pushes, opened_at)
    if error is not None:
        return degraded(
            GUARD,
            f"every recorded push to `{branch}` predates PR #{pr_number} opening, and its commit list "
            f"could not be read ({error}) to tell its own pushes from an earlier PR's; content-unverified",
        )
    if found is None:
        return degraded(
            GUARD,
            f"no PushEvent from PR #{pr_number}'s lifetime inside the events window — {ignored} earlier "
            f"push(es) to `{branch}` predate the PR and are not among its commits (a reused branch name, "
            f"or heads replaced before opening), so they were not compared; content-unverified",
        )
    last_push, pushed_at = found
    if _parse_ts(opened_at) is None:
        summary(
            f"{GUARD}: PR_CREATED_AT unavailable — compared against the branch's newest push without "
            f"PR-lifetime filtering (a reused branch name can false-alarm here)."
        )
    elif ignored:
        summary(
            f"{GUARD}: ignored {ignored} push(es) to `{branch}` from before PR #{pr_number} opened that "
            f"are not among its commits (a reused branch name, or heads replaced before opening)."
        )

    if last_push == head_sha:
        summary(
            f"{GUARD}: PR #{pr_number} merged head `{head_sha[:9]}` matches the newest "
            f"recorded push from this PR's lifetime — no contradiction found (the events feed can lag; this is evidence, not proof)."
        )
        return 0

    try:
        cmp = gh_json("api", f"repos/{repo}/compare/{head_sha}...{last_push}")
    except GhError as exc:
        return degraded(GUARD, f"compare `{head_sha[:9]}...{last_push[:9]}` failed ({type(exc).__name__}); merge of PR #{pr_number} is content-unverified")

    status = cmp.get("status")
    if status in ("identical", "behind"):
        # The merged head already contains the last recorded push (e.g.
        # GitHub's own update-branch merge advanced the head past it).
        summary(
            f"{GUARD}: PR #{pr_number} merged head contains the newest recorded push from "
            f"this PR's lifetime (`{last_push[:9]}`, {status}) — no contradiction found (events feed can lag; evidence, not proof)."
        )
        return 0

    if status == "diverged":
        superseded = superseded_by_force_push(
            repo, pr_number, head_sha, last_push, pushed_at, merged_at
        )
        if superseded is not None:
            fp_sha, fp_at = superseded
            return degraded(
                GUARD,
                f"newest recorded push to `{branch}` (`{last_push[:9]}` at {pushed_at}) "
                f"predates force-push `{fp_sha[:9]}` ({fp_at}) on PR #{pr_number}, which "
                f"is contained in merged head `{head_sha[:9]}` — events feed lagged across "
                f"a history rewrite; merge of PR #{pr_number} is content-unverified",
            )

    # ahead / diverged: the last push carries commits the merge does not.
    commits = cmp.get("commits", [])
    commit_lines = "\n".join(
        f"- `{c['sha'][:9]}` {c['commit']['message'].splitlines()[0]}" for c in commits
    ) or "(compare returned no commit detail — inspect the compare URL below)"

    title = f"PR #{pr_number} merged WITHOUT the final push to `{branch}`"
    body = f"""PR #{pr_number} merged with head `{head_sha}`, but the latest recorded
push to `{branch}` during this PR's lifetime was `{last_push}`
({pushed_at}) — and that push carries commits the merged head does not
(compare status: `{status}`). This
matches the stale-head variant of the PR #1610 loss mode: everything
reads green while a pushed commit never reaches master.

Commits in the last push but not in the merge:

{commit_lines}

Compare: {cmp.get('html_url', f'https://github.com/{repo}/compare/{head_sha}...{last_push}')}

**Re-land recipe:**

```
git fetch origin
git switch -c reland-pr-{pr_number} origin/master
git cherry-pick {' '.join(c['sha'] for c in commits) if commits else '<missing shas>'}
```

then open a fresh PR. Close this issue once re-landed or explicitly discarded.

_Filed by merge-content-check.yml. The head branch may already be deleted;
the commits remain fetchable by SHA short-term, and survive in the pushing
session's local clone/reflog._"""

    try:
        file_or_comment_finding(repo, fingerprint_marker(f"{GUARD} pr-{pr_number}"), title, body)
        filed = "a ci-finding issue was filed/updated"
    except GhError as exc:
        filed = f"ISSUE FILING FAILED ({type(exc).__name__}) — the red X on this run is the only surface"

    print(f"::error::{GUARD}: PR #{pr_number} merged without the final push to `{branch}` ({last_push[:9]} vs merged {head_sha[:9]}); {filed}")
    summary(
        f"**{GUARD}: CONTENT MISSING.** PR #{pr_number} merged `{head_sha[:9]}` but the "
        f"PR's last recorded push was `{last_push[:9]}` ({status}). {filed}."
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
