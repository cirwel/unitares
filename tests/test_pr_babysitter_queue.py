"""pr-babysitter.sh keeps exactly one maintainer-approved PR armed at a time.

The script is driven against a fake `gh` on PATH. Reads (`gh pr list`,
`gh pr view`, `gh api .../commits/<base>`, `gh api .../timeline`) answer from
fixture files; every other call is recorded, so the tests assert exactly what
the script would have mutated.
"""

from __future__ import annotations

import base64
import json
import os
import shutil
import subprocess
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest


REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts/ops/pr-babysitter.sh"
LABEL = "approved-to-merge"
RETRIED = "merge-retried"

FAKE_GH = r"""#!/usr/bin/env bash
d="$FAKE_GH_DIR"
case "$1 $2" in
  "pr list")
    # A later read in the same tick may see a changed world (prs_live.json).
    if [ -f "$d/prs_live.json" ] && [ -f "$d/listed_once" ]; then cat "$d/prs_live.json"; else cat "$d/prs.json"; fi
    [ -f "$d/listed_once" ] && : > "$d/listed_twice"
    : > "$d/listed_once"
    exit 0 ;;
  "pr view")
    if [ "${7:-}" = "statusCheckRollup" ]; then
      f="$d/rollup_$3.json"
    elif [ "${7:-}" = "headRefOid,labels" ]; then
      # The live re-read before a declared draft is promoted.
      [ -f "$d/live_$3.json" ] && { cat "$d/live_$3.json"; exit 0; }
      jq --argjson n "$3" '.[] | select(.number == $n) | {headRefOid, labels}' "$d/prs.json"
      exit 0
    else
      f="$d/state_${5//\//_}_$3"
    fi
    [ -f "$f" ] && { cat "$f"; exit 0; }
    exit 1 ;;
esac
if [ "$1" = "api" ]; then
  case "$*" in
    */pulls/*/commits*)
      n=$(sed -E 's#.*pulls/([0-9]+)/commits.*#\1#' <<<"$*")
      cat "$d/commits_$n.json" 2>/dev/null || echo '[]'
      exit 0 ;;
    */compare/*)
      sha="${2##*...}"
      echo "$2" >> "$d/compares.log"
      f="$d/compare_$sha.json"
      [ -f "$f" ] && { cat "$f"; exit 0; }
      [ -f "$d/compare_default_missing" ] && exit 1
      printf '{"files":[{"filename":"f","status":"modified","sha":"b%s","patch":"@@ -1 +1 @@\\n+%s"}]}' "$sha" "$sha"
      exit 0 ;;
    */issues/*/comments*)
      n=$(sed -E 's#.*issues/([0-9]+)/comments.*#\1#' <<<"$*")
      [ -f "$d/comments_$n.fail" ] && exit 1
      cat "$d/comments_$n.txt" 2>/dev/null
      exit 0 ;;
    */contents/*)
      req="${2#*/contents/}"
      ref="${req##*?ref=}"
      cpath="${req%%\?*}"
      safe="${cpath//\//__}"
      if [ -f "$d/contents_${ref}_${safe}" ]; then
        base64 < "$d/contents_${ref}_${safe}" | tr -d '\n'; echo
        exit 0
      fi
      if [ -f "$d/contents_${safe}" ]; then
        base64 < "$d/contents_${safe}" | tr -d '\n'; echo
        exit 0
      fi
      [ "$cpath" = "scripts/dev/governance_sensitivity_manifest.tsv" ] || exit 1
      [ -f "$d/manifest_remote.tsv" ] || exit 1
      base64 < "$d/manifest_remote.tsv" | tr -d '\n'; echo
      exit 0 ;;
    */timeline*)
      n=$(sed -E 's#.*issues/([0-9]+)/timeline.*#\1#' <<<"$*")
      [ -f "$d/timeline_$n.fail" ] && exit 1
      # After the tick's live re-read, the label history may have moved on.
      if [ -f "$d/timeline_${n}_later.json" ] && [ -f "$d/listed_twice" ]; then
        cat "$d/timeline_${n}_later.json"; exit 0
      fi
      cat "$d/timeline_$n.json" 2>/dev/null || echo '[]'
      exit 0 ;;
    */check-runs*)
      sha=$(sed -E 's#.*commits/([^/]+)/check-runs.*#\1#' <<<"$*")
      [ -f "$d/checkruns_$sha.fail" ] && exit 1
      runs=$(cat "$d/checkruns_$sha.json" 2>/dev/null \
        || echo '{"check_runs":[{"name":"review","completed_at":"2026-01-01T00:00:00Z","output":{"title":"clean (codex, antigravity)"}}]}')
      # Like GitHub, return only the newest run of each name unless asked for all.
      case "$*" in
        *filter=all*)
          echo "$runs"
          if [[ "$*" != *check_name=review* && -f "$d/earlier_$sha.json" ]]; then
            cat "$d/earlier_$sha.json"
          fi ;;
        *) jq -c '.check_runs |= (group_by(.name) | map(max_by(.started_at // .completed_at // "")))' <<<"$runs" ;;
      esac
      exit 0 ;;
    */commits/*/status*)
      # A head's commit statuses (combined status); none unless a fixture says so.
      sha=$(sed -E 's#.*commits/([^/]+)/status.*#\1#' <<<"$*")
      echo "$sha" >> "$d/status_reads.log"
      [ -f "$d/status_$sha.fail" ] && exit 1
      cat "$d/status_$sha.json" 2>/dev/null || echo '{"state":"pending","statuses":[]}'
      exit 0 ;;
    */commits/*)
      case "$*" in
        *--jq*)
          # A later read in the same tick may see master moved (base_moved).
          if [ -f "$d/base_moved" ] && [ -f "$d/base_read_once" ]; then cat "$d/base_moved"; else cat "$d/base_date"; fi
          : > "$d/base_read_once" ;;
        *)
          sha="${2##*/commits/}"
          printf '{"sha":"%s","parents":[{"sha":"parent_%s"}]}\n' "$sha" "$sha" ;;
      esac
      exit 0 ;;
  esac
fi
printf '%s\n' "${*//$'\n'/ }" >> "$d/calls.log"
if [ -f "$d/arm_base_updated" ]; then
  while IFS= read -r pattern; do
    [ -n "$pattern" ] && [[ "$*" == *"$pattern"* ]] && { echo "[pr-queue] base updated; fresh head checks and approval validation are required" >&2; exit 3; }
  done < "$d/arm_base_updated"
fi
if [ -f "$d/arm_wrapper_error" ]; then
  while IFS= read -r pattern; do
    [ -n "$pattern" ] && [[ "$*" == *"$pattern"* ]] && { echo "[pr-queue] refused: required GitHub readiness read failed" >&2; exit 2; }
  done < "$d/arm_wrapper_error"
fi
if [ -f "$d/refuse" ]; then
  while IFS= read -r pattern; do
    [ -n "$pattern" ] && [[ "$*" == *"$pattern"* ]] && { echo "fake gh wrapper refused: $pattern" >&2; exit 2; }
  done < "$d/refuse"
fi
if [ -f "$d/fail" ]; then
  while IFS= read -r pattern; do
    [ -n "$pattern" ] && [[ "$*" == *"$pattern"* ]] && { echo "fake gh refused: $pattern" >&2; exit 1; }
  done < "$d/fail"
fi
exit 0
"""

pytestmark = pytest.mark.skipif(
    shutil.which("jq") is None or shutil.which("bash") is None,
    reason="pr-babysitter.sh needs bash and jq",
)


def _iso(minutes_ago: float) -> str:
    moment = datetime.now(timezone.utc) - timedelta(minutes=minutes_ago)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _check(
    name: str,
    conclusion: str = "SUCCESS",
    run: int = 100,
    status: str = "COMPLETED",
    *,
    started_min_ago: float | None = None,
    completed_min_ago: float | None = None,
) -> dict:
    entry = {
        "__typename": "CheckRun",
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "detailsUrl": f"https://github.com/o/r/actions/runs/{run}/job/{run * 10}",
    }
    if started_min_ago is not None:
        entry["startedAt"] = _iso(started_min_ago)
    if completed_min_ago is not None:
        entry["completedAt"] = _iso(completed_min_ago)
    return entry


def _pr(
    number: int,
    *,
    title: str | None = None,
    labels: tuple[str, ...] = (LABEL,),
    draft: bool = False,
    armed_min_ago: float | None = None,
    mergeable: str = "MERGEABLE",
    state: str = "BLOCKED",
    base: str = "master",
    checks: list[dict] | None = None,
    body: str = "",
    head: str | None = None,
    review: str | None = "SUCCESS",
    fork: bool = False,
    author: str = "alice",
) -> dict:
    rollup = list(checks) if checks is not None else [_check("test")]
    if review is not None:
        rollup.append(_check("review", review, run=900))
    return {
        "number": number,
        "title": title or f"fix: change {number}",
        "isDraft": draft,
        "mergeable": mergeable,
        "mergeStateStatus": state,
        "autoMergeRequest": (
            {"mergeMethod": "SQUASH", "enabledAt": _iso(armed_min_ago)} if armed_min_ago is not None else None
        ),
        "baseRefName": base,
        "labels": [{"name": label} for label in labels],
        "statusCheckRollup": rollup,
        "body": body,
        "headRefOid": head or f"sha{number}",
        "isCrossRepository": fork,
        "author": {"login": author},
    }


def _timeline(labelled_min_ago: float | None = 10, pushed_min_ago: float | None = 20, updater_min_ago=None) -> list:
    events: list[dict] = []
    if pushed_min_ago is not None:
        events.append(
            {"event": "committed", "committer": {"name": "alice", "date": _iso(pushed_min_ago)}, "message": "fix: x"}
        )
    if updater_min_ago is not None:
        # GitHub's updater / `gh pr update-branch`: never counts as a push.
        events.append(
            {
                "event": "committed",
                "committer": {"name": "GitHub", "date": _iso(updater_min_ago)},
                "message": "Merge branch 'master' into claude/x",
            }
        )
    if labelled_min_ago is not None:
        events.append({"event": "labeled", "label": {"name": LABEL}, "created_at": _iso(labelled_min_ago)})
    return events


def _empty_manifest(tmp_path: Path) -> Path:
    path = tmp_path / "manifest.tsv"
    if not path.exists():
        path.write_text("# path<TAB>symbol_regex<TAB>why\n")
    return path


def _review_policy(tmp_path: Path, *globs: str) -> Path:
    # No auth path matches by default, so the review hold stays out of the way.
    path = tmp_path / "review_policy.json"
    if globs or not path.exists():
        path.write_text(json.dumps({"second_family_paths": list(globs) or ["nothing/matches/*"]}))
    return path


def _run(
    tmp_path: Path,
    prs: list[dict],
    *,
    timelines: dict[int, list] | None = None,
    base_idle_min: float = 1,
    states: dict[str, str] | None = None,
    fail: tuple[str, ...] = (),
    refuse: tuple[str, ...] = (),
    compares: dict[str, dict | None] | None = None,
    rollups: dict[int, list[dict] | None] | None = None,
    timeline_fails: tuple[int, ...] = (),
    arms: dict[int, float] | None = None,
    arm_subjects: dict[int, str] | None = None,
    expect_rc: int = 0,
    base_checks: list[dict] | str | None = None,
    base_statuses: list[dict] | None = None,
    **env: str,
) -> tuple[list[str], str]:
    d = tmp_path / "gh"
    d.mkdir(exist_ok=True)
    gh = d / "gh"
    gh.write_text(FAKE_GH)
    gh.chmod(0o755)
    (d / "prs.json").write_text(json.dumps(prs))
    for stale in ("listed_once", "base_read_once"):
        (d / stale).unlink(missing_ok=True)
    base_sha = _iso(base_idle_min)
    (d / "base_date").write_text(base_sha + "\n")
    # The check runs on that base commit (the fake reads the base as this value).
    if base_checks == "unreadable":
        (d / f"checkruns_{base_sha}.fail").write_text("")
    elif base_checks is not None:
        (d / f"checkruns_{base_sha}.json").write_text(json.dumps({"check_runs": base_checks}))
    if base_statuses is not None:
        (d / f"status_{base_sha}.json").write_text(json.dumps({"state": "failure", "statuses": base_statuses}))
    (d / "calls.log").write_text("")
    (d / "fail").write_text("\n".join(fail) + "\n")
    (d / "refuse").write_text("\n".join(refuse) + "\n")
    timelines = timelines or {}
    for pr in prs:
        (d / f"timeline_{pr['number']}.json").write_text(json.dumps(timelines.get(pr["number"], _timeline())))
    for stale in d.glob("timeline_*.fail"):
        stale.unlink()
    for number in timeline_fails:
        (d / f"timeline_{number}.fail").write_text("")
    for sha, payload in (compares or {}).items():
        target = d / f"compare_{sha}.json"
        # None: GitHub will not return it (unknown SHA, API error).
        target.write_text("not json" if payload is None else json.dumps(payload))
    for stale in d.glob("rollup_*.json"):
        stale.unlink()
    for number, full_checks in (rollups or {}).items():
        if full_checks is not None:
            (d / f"rollup_{number}.json").write_text(json.dumps({"statusCheckRollup": full_checks}))
    state_file = tmp_path / "state" / "approvals"
    if arms:
        # Arms this script made: the arming time and stored subject must match.
        state_file.parent.mkdir(exist_ok=True)
        with (tmp_path / "state" / "approvals.arms").open("a") as handle:
            for number, minutes_ago in arms.items():
                subject = (arm_subjects or {}).get(number, "")
                key = "default" if not subject else "b64:" + base64.b64encode(subject.encode()).decode()
                handle.write(f"{number} {_iso(minutes_ago)} {key}\n")
    for key, value in (states or {}).items():
        repo, number = key.split("#")
        (d / f"state_{repo.replace('/', '_')}_{number}").write_text(value + "\n")
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env={
            **os.environ,
            "PATH": f"{d}{os.pathsep}{os.environ['PATH']}",
            "FAKE_GH_DIR": str(d),
            "PR_BABYSITTER_REPO": "o/r",
            "PR_QUEUE_BASE": "master",
            "PR_QUEUE_STATE_FILE": str(state_file),
            "PR_QUEUE_NOTIFY": "0",
            "PR_QUEUE_READ_RETRY_DELAY": "0",
            "PR_QUEUE_REVIEW_POLICY": str(_review_policy(tmp_path)),
            "PR_QUEUE_SENSITIVITY_MANIFEST": str(_empty_manifest(tmp_path)),
            # The queue's default is no extra required check (review is
            # advisory); these tests exercise the opt-in gate.
            "PR_QUEUE_REQUIRED_CHECKS": "review",
            **env,
        } if "PR_QUEUE_SENSITIVITY_MANIFEST_UNSET" not in env else {
            **{k: v for k, v in os.environ.items() if k != "PR_QUEUE_SENSITIVITY_MANIFEST"},
            "PATH": f"{d}{os.pathsep}{os.environ['PATH']}",
            "FAKE_GH_DIR": str(d),
            "PR_BABYSITTER_REPO": "o/r",
            "PR_QUEUE_BASE": "master",
            "PR_QUEUE_STATE_FILE": str(state_file),
            "PR_QUEUE_NOTIFY": env.get("PR_QUEUE_NOTIFY", "0"),
            "PR_QUEUE_READ_RETRY_DELAY": "0",
            "PR_QUEUE_REVIEW_POLICY": str(_review_policy(tmp_path)),
        },
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == expect_rc, result.stdout + result.stderr
    return [line for line in (d / "calls.log").read_text().splitlines() if line], result.stdout


def _arm(n: int, head: str | None = None, *, title: str | None = None, model: str | None = None,
         body: str | None = None) -> str:
    subject = f" --subject {title or f'fix: change {n}'} [model:{model}] (#{n})" if model else ""
    # The fake gh logs each call on one line, so the body's newlines read as spaces.
    squash = f" --body {body.replace(chr(10), ' ')}" if body is not None else ""
    return f"pr merge {n} -R o/r --auto --squash{subject}{squash} --match-head-commit {head or f'sha{n}'}"


AGENT = "11111111-2222-4333-8444-555555555555"


def _commits(tmp_path: Path, n: int, commits: list[dict]) -> None:
    d = tmp_path / "gh"
    d.mkdir(exist_ok=True)
    (d / f"commits_{n}.json").write_text(json.dumps(commits))


def _commit(message: str, name: str = "Kenny Wang", email: str = "k@example.org") -> dict:
    return {"commit": {"message": message, "author": {"name": name, "email": email}}}


def _run_squash_functions(names: tuple[str, ...], command: str, *args: str) -> str:
    """Run the production formatting functions without starting a queue tick."""
    script = SCRIPT.read_text()
    definitions = "\n".join(
        script[script.index(f"{name}() {{"):].split("\n}\n", 1)[0] + "\n}"
        for name in names
    )
    return subprocess.run(
        ["bash", "-c", definitions + "\n" + command, "_", *args],
        text=True, capture_output=True, check=True,
    ).stdout


# --- the queue -----------------------------------------------------------------


def test_the_agent_model_survives_in_the_squash_subject(tmp_path: Path) -> None:
    body = """Classification: fix

---
Model: openai/gpt-5.3-codex
UNITARES agent: 11111111-2222-4333-8444-555555555555
"""
    calls, _ = _run(tmp_path, [_pr(1, title="fix: make attribution durable", body=body)])
    assert calls == [
        _arm(1, title="fix: make attribution durable", model="openai/gpt-5.3-codex",
             body=f"Model: openai/gpt-5.3-codex\nUNITARES agent: {AGENT}")
    ]


def test_the_last_model_signature_controls_the_squash_subject() -> None:
    body = "Model: claude-old\nnotes\nModel: claude-opus-5-5\nUNITARES agent: 11111111-2222-4333-8444-555555555555"
    formatted = _run_squash_functions(
        ("squash_subject", "squash_signature"), 'squash_subject "$1"\nsquash_signature "$1"',
        json.dumps({"number": 1, "title": "fix: example", "body": body}),
    )
    assert formatted == f"fix: example [model:claude-opus-5-5] (#1)\nModel: claude-opus-5-5\nUNITARES agent: {AGENT}\n"


@pytest.mark.parametrize("changed", ["title", "model", "agent"])
def test_an_armed_subject_is_refreshed_after_signed_metadata_changes(tmp_path: Path, changed: str) -> None:
    old_body = f"Model: gpt-5-old\nUNITARES agent: {AGENT}"
    first, _ = _run(tmp_path, [_pr(1, title="fix: old title", body=old_body)])
    assert first == [_arm(1, title="fix: old title", model="gpt-5-old", body=old_body)]

    new_title = "fix: new title" if changed == "title" else "fix: old title"
    new_model = "gpt-5-new" if changed == "model" else "gpt-5-old"
    new_agent = "99999999-2222-4333-8444-555555555555" if changed == "agent" else AGENT
    new_body = f"Model: {new_model}\nUNITARES agent: {new_agent}"
    armed = _pr(1, title=new_title, body=new_body, armed_min_ago=0.2, state="BLOCKED")
    second, out = _run(tmp_path, [armed])
    assert second == ["pr merge 1 -R o/r --disable-auto"]
    assert "title or signature changed" in out

    third, _ = _run(tmp_path, [_pr(1, title=new_title, body=new_body)])
    assert third == [_arm(1, title=new_title, model=new_model, body=new_body)]


def _legacy_arm(tmp_path: Path, number: int, minutes_ago: float = 20) -> None:
    path = tmp_path / "state" / "approvals.arms"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{number} {_iso(minutes_ago)}\n")


def test_an_unsigned_legacy_arm_keeps_githubs_default_subject(tmp_path: Path) -> None:
    _legacy_arm(tmp_path, 1)
    calls, _ = _run(tmp_path, [_pr(1, armed_min_ago=20, state="BLOCKED")])
    assert calls == []


def test_a_signed_legacy_arm_refreshes_once_with_an_accurate_reason(tmp_path: Path) -> None:
    _legacy_arm(tmp_path, 1)
    body = "Model: gpt-5\nUNITARES agent: 11111111-2222-4333-8444-555555555555"
    calls, out = _run(tmp_path, [_pr(1, body=body, armed_min_ago=20, state="BLOCKED")])
    assert calls == ["pr merge 1 -R o/r --disable-auto"]
    assert "predates model-subject journaling" in out
    assert "needs its squash subject refreshed; nothing else armed" in out
    assert "waiting on a required check" not in out


@pytest.mark.parametrize(
    "model",
    ["unavailable", "Gemini 3.1 Pro"],
)
def test_an_unusable_model_signature_keeps_githubs_default_subject(tmp_path: Path, model: str) -> None:
    body = f"Model: {model}\nUNITARES agent: {AGENT}"
    calls, _ = _run(tmp_path, [_pr(1, body=body)])
    expected = f"Model: unavailable\nUNITARES agent: {AGENT}" if model == "unavailable" else f"UNITARES agent: {AGENT}"
    assert calls == [_arm(1, body=expected)]


@pytest.mark.parametrize("model", ["gpt-5] --admin", "<actual model identifier>"])
def test_model_lines_with_invalid_characters_are_omitted(model: str) -> None:
    formatted = _run_squash_functions(
        ("squash_subject", "squash_signature"), 'squash_subject "$1"\nsquash_signature "$1"',
        json.dumps({"number": 1, "title": "fix: example", "body": f"Model: {model}\nUNITARES agent: {AGENT}"}),
    )
    assert formatted == f"\nUNITARES agent: {AGENT}\n"


def test_the_squash_body_lists_commits_credits_authors_and_ends_with_the_signature(tmp_path: Path) -> None:
    _commits(tmp_path, 1, [
        _commit("fix: first\n\nwhy it was wrong\n"),
        _commit("fix: second\n\nCo-authored-by: Pat <p@example.org>", name="unitares-agents[bot]",
                email="342195540+unitares-agents[bot]@users.noreply.github.com"),
        # A base merge (two parents) is not listed; GitHub's own web-flow author is not credited.
        {**_commit("Merge branch 'master' into claude/x", name="GitHub", email="noreply@github.com"),
         "parents": [{"sha": "a"}, {"sha": "b"}]},
        _commit("fix: third"),
    ])
    body = f"Classification: fix\n\n---\nModel: claude-opus-5-5\nUNITARES agent: {AGENT}\n"
    calls, _ = _run(tmp_path, [_pr(1, body=body)])
    assert calls == [_arm(1, model="claude-opus-5-5", body=(
        "* fix: first\n\nwhy it was wrong\n\n"
        "* fix: second\n\nCo-authored-by: Pat <p@example.org>\n\n"
        "* fix: third\n\n"
        "---------\n\n"
        f"Model: claude-opus-5-5\nUNITARES agent: {AGENT}\n\n"
        "Co-authored-by: Kenny Wang <k@example.org>\n"
        "Co-authored-by: unitares-agents[bot] <342195540+unitares-agents[bot]@users.noreply.github.com>\n"
        "Co-authored-by: Pat <p@example.org>"
    ))]


def test_a_fix_prs_detection_record_lands_above_the_signature(tmp_path: Path) -> None:
    _commits(tmp_path, 1, [_commit("fix: only")])
    body = (f"Classification: fix\n\n```\nDetected-by: check:example\n```\n"
            "Detected-at: 2026-11-04\nDefect-in: #2831\nDetected-by: operator\n"
            "Detection-trigger: unprompted\nDetection-record: none\n\n"
            f"Model: gpt-5\nUNITARES agent: {AGENT}\n")
    calls, _ = _run(tmp_path, [_pr(1, body=body)])
    assert calls == [_arm(1, model="gpt-5", body=(
        "* fix: only\n\n"
        "---------\n\n"
        "Defect-in: #2831\nDetected-by: operator\nDetection-trigger: unprompted\n"
        "Detected-at: 2026-11-04\nDetection-record: none\n"
        f"Model: gpt-5\nUNITARES agent: {AGENT}\n\n"
        "Co-authored-by: Kenny Wang <k@example.org>"
    ))]


def test_a_fenced_or_quoted_example_after_the_record_does_not_replace_it() -> None:
    body = ("Classification: fix\n\nDefect-in: #2831\nDetected-by: operator\n"
            "Detection-trigger: unprompted\nDetected-at: 2026-11-04\nDetection-record: none\n\n"
            "```text\nDetected-by: check:example\n```\n> Detected-at: 2020-01-01\n"
            "~~~~\nDefect-in: #1\n~~~\n~~~~\n\n"
            f"Model: gpt-5\nUNITARES agent: {AGENT}\n")
    signature = _run_squash_functions(("squash_signature",), 'squash_signature "$1"', json.dumps({"body": body}))
    assert signature == (
        "Defect-in: #2831\nDetected-by: operator\nDetection-trigger: unprompted\n"
        "Detected-at: 2026-11-04\nDetection-record: none\n"
        f"Model: gpt-5\nUNITARES agent: {AGENT}\n"
    )


def test_the_co_author_credits_stay_a_trailer_block_git_can_parse() -> None:
    out = _run_squash_functions(
        ("squash_signature", "squash_body"), 'squash_body "$1" "$(squash_signature "$2")"',
        json.dumps([_commit("fix: only")]),
        json.dumps({"body": f"Model: gpt-5\nUNITARES agent: {AGENT}"}),
    )
    parsed = subprocess.run(["git", "interpret-trailers", "--parse"], input="fix: x\n\n" + out,
                            text=True, capture_output=True, check=True).stdout
    assert parsed == "Co-authored-by: Kenny Wang <k@example.org>\n"


def test_an_unsigned_pr_keeps_githubs_default_body(tmp_path: Path) -> None:
    _commits(tmp_path, 1, [_commit("fix: only")])
    calls, _ = _run(tmp_path, [_pr(1, body="Classification: fix")])
    assert calls == [_arm(1)]


def test_a_branch_too_long_to_list_arms_with_the_default_body_and_does_not_hold_the_queue(
        tmp_path: Path) -> None:
    _commits(tmp_path, 1, [_commit(f"fix: {i}") for i in range(250)])
    body = f"Model: gpt-5\nUNITARES agent: {AGENT}"
    calls, out = _run(tmp_path, [_pr(1, body=body)])
    assert calls == [_arm(1, model="gpt-5")]
    assert "could not be listed in full" in out
    # Armed with the signature in its key, so the next tick sees it as current.
    again, _ = _run(tmp_path, [_pr(1, body=body, armed_min_ago=0.2, state="BLOCKED")])
    assert again == []


def test_arms_in_approval_order_not_pr_number(tmp_path: Path) -> None:
    calls, _ = _run(
        tmp_path,
        [_pr(10), _pr(12), _pr(11)],
        timelines={10: _timeline(5), 12: _timeline(12), 11: _timeline(8)},
    )
    assert calls == [_arm(12)]


def test_never_arms_unlabelled_draft_or_stacked_prs(tmp_path: Path) -> None:
    calls, _ = _run(
        tmp_path,
        [_pr(5, labels=()), _pr(6, draft=True), _pr(7, labels=("automerge-hold",)), _pr(8, base="claude/parent")],
    )
    assert calls == []


def test_arming_never_asks_gh_to_delete_a_branch(tmp_path: Path) -> None:
    # The repo deletes merged branches itself; gh's --delete-branch would also
    # touch a local branch in launchd's working directory, the deploy tree.
    calls, _ = _run(tmp_path, [_pr(1)])
    assert calls == [_arm(1)] and "--delete-branch" not in calls[0]


def test_a_push_after_approval_makes_it_stale(tmp_path: Path) -> None:
    calls, out = _run(
        tmp_path,
        [_pr(1), _pr(2)],
        timelines={1: _timeline(labelled_min_ago=10, pushed_min_ago=5), 2: _timeline(8)},
    )
    assert calls == [_arm(2)]
    assert "#1 has a commit from" in out and "remove and re-add approved-to-merge" in out


def test_base_update_merges_do_not_make_approval_stale(tmp_path: Path) -> None:
    calls, _ = _run(tmp_path, [_pr(1)], timelines={1: _timeline(10, 20, updater_min_ago=5)})
    assert calls == [_arm(1)]


def test_merge_after_an_open_pr_waits(tmp_path: Path) -> None:
    calls, out = _run(
        tmp_path,
        [_pr(1, body="Merge after #7 lands."), _pr(2, body="merge after owner/plugin#165")],
        timelines={1: _timeline(12), 2: _timeline(8)},
        states={"o/r#7": "OPEN", "owner/plugin#165": "OPEN"},
    )
    assert calls == []
    assert "#1 waits on o/r#7 (OPEN)" in out
    assert "#2 waits on owner/plugin#165 (OPEN)" in out


def test_merge_after_a_merged_pr_proceeds(tmp_path: Path) -> None:
    calls, _ = _run(
        tmp_path, [_pr(1, body="Merge after owner/plugin#165.")], states={"owner/plugin#165": "MERGED"}
    )
    assert calls == [_arm(1)]


def test_an_unreadable_dependency_fails_closed(tmp_path: Path) -> None:
    calls, out = _run(tmp_path, [_pr(1, body="merge after #9")])
    assert calls == []
    assert "UNREADABLE" in out


def test_unknown_mergeability_holds_the_order(tmp_path: Path) -> None:
    # Right after a merge GitHub is still computing; a later PR must not jump ahead.
    calls, _ = _run(
        tmp_path, [_pr(1, mergeable="UNKNOWN"), _pr(2)], timelines={1: _timeline(12), 2: _timeline(8)}
    )
    assert calls == []


def test_conflicting_is_skipped_to_the_next(tmp_path: Path) -> None:
    calls, out = _run(
        tmp_path, [_pr(1, mergeable="CONFLICTING"), _pr(2)], timelines={1: _timeline(12), 2: _timeline(8)}
    )
    assert calls == [_arm(2)]
    assert "#1 queued but CONFLICTING" in out


def test_a_run_waiting_for_approval_is_skipped_not_rerun(tmp_path: Path) -> None:
    calls, out = _run(tmp_path, [_pr(1, state="BLOCKED", checks=[_check("test", "ACTION_REQUIRED")])])
    assert calls == []
    assert "#1 requires action on test (ACTION_REQUIRED); skipped" in out


def test_pending_checks_do_not_block_arming(tmp_path: Path) -> None:
    calls, _ = _run(tmp_path, [_pr(8, state="BLOCKED", checks=[_check("test", "", status="IN_PROGRESS")])])
    assert calls == [_arm(8)]


# --- failed checks ---------------------------------------------------------------


def test_failed_on_an_up_to_date_head_is_marked_then_rerun_once(tmp_path: Path) -> None:
    checks = [
        _check("test", "FAILURE", run=77),
        _check("smoke", "FAILURE", run=77),
        _check("scope", "TIMED_OUT", run=78),
        _check("validate", "SUCCESS", run=79),
    ]
    calls, _ = _run(
        tmp_path,
        [_pr(9, state="BLOCKED", checks=checks), _pr(10)],
        timelines={9: _timeline(12), 10: _timeline(8)},
    )
    assert calls == [
        f"pr edit 9 -R o/r --add-label {RETRIED}",
        "run rerun 77 --failed -R o/r",
        "run rerun 78 --failed -R o/r",
        # The retrying PR does not hold up the rest of the queue.
        _arm(10),
    ]


def test_failed_while_its_run_is_still_going_waits(tmp_path: Path) -> None:
    checks = [_check("smoke", "FAILURE", run=77), _check("shard", "", run=77, status="IN_PROGRESS")]
    calls, _ = _run(tmp_path, [_pr(9, state="BLOCKED", checks=checks)])
    assert calls == []


def test_failed_after_its_retry_is_skipped(tmp_path: Path) -> None:
    calls, out = _run(
        tmp_path, [_pr(9, labels=(LABEL, RETRIED), state="BLOCKED", checks=[_check("test", "FAILURE")])]
    )
    assert calls == []
    assert "still failing after one retry" in out


def test_no_rerun_without_the_marker(tmp_path: Path) -> None:
    # If the marker cannot land (label missing, API error), re-running would repeat every tick.
    calls, out = _run(
        tmp_path, [_pr(9, state="BLOCKED", checks=[_check("test", "FAILURE")])], fail=("--add-label",)
    )
    assert calls == [f"pr edit 9 -R o/r --add-label {RETRIED}"]
    assert "not re-running" in out


def test_a_failed_rollback_says_the_retry_is_spent(tmp_path: Path) -> None:
    _, out = _run(
        tmp_path,
        [_pr(9, state="BLOCKED", checks=[_check("test", "FAILURE", run=77)])],
        fail=("run rerun", "--remove-label"),
    )
    assert "could not be removed; remove it by hand" in out
    assert "retry not spent" not in out


def test_a_retry_that_started_nothing_is_not_spent(tmp_path: Path) -> None:
    calls, out = _run(
        tmp_path, [_pr(9, state="BLOCKED", checks=[_check("test", "FAILURE", run=77)])], fail=("run rerun",)
    )
    assert calls == [
        f"pr edit 9 -R o/r --add-label {RETRIED}",
        "run rerun 77 --failed -R o/r",
        f"pr edit 9 -R o/r --remove-label {RETRIED}",
    ]
    assert "retry not spent (1 of 3)" in out
    assert "run 77 did not re-run: fake gh refused: run rerun" in out


def _refused(tmp_path: Path, *lines: str) -> None:
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    (state / "approvals.reruns").write_text("".join(f"{line}\n" for line in lines))


def test_a_rerun_refused_on_every_try_leaves_the_marker_on(tmp_path: Path) -> None:
    # Toggling the marker every tick buried #2975's timeline (#3036).
    _refused(tmp_path, "9 sha9", "9 sha9")
    calls, out = _run(
        tmp_path, [_pr(9, state="BLOCKED", checks=[_check("test", "FAILURE", run=77)])], fail=("run rerun",)
    )
    assert calls == [
        f"pr edit 9 -R o/r --add-label {RETRIED}",
        "run rerun 77 --failed -R o/r",
    ]
    assert f"no re-run started in 3 tries on sha9; leaving {RETRIED} on" in out
    assert (tmp_path / "state" / "approvals.reruns").read_text().count("9 sha9") == 3


def test_a_refusal_that_cannot_be_recorded_leaves_the_marker_on(tmp_path: Path) -> None:
    # Uncounted refusals would never run out of tries.
    (tmp_path / "state" / "approvals.reruns").mkdir(parents=True)
    calls, out = _run(
        tmp_path, [_pr(9, state="BLOCKED", checks=[_check("test", "FAILURE", run=77)])], fail=("run rerun",)
    )
    assert calls == [
        f"pr edit 9 -R o/r --add-label {RETRIED}",
        "run rerun 77 --failed -R o/r",
    ]
    assert "the refusal could not be recorded" in out


def test_refused_tries_count_per_head(tmp_path: Path) -> None:
    _refused(tmp_path, "9 old", "9 old", "9 old", "10 sha9")
    calls, out = _run(
        tmp_path, [_pr(9, state="BLOCKED", checks=[_check("test", "FAILURE", run=77)])], fail=("run rerun",)
    )
    assert calls[-1] == f"pr edit 9 -R o/r --remove-label {RETRIED}"
    assert "retry not spent (1 of 3)" in out


def test_a_marker_left_on_after_refusals_does_not_claim_a_retry(tmp_path: Path) -> None:
    _refused(tmp_path, "9 sha9", "9 sha9", "9 sha9")
    calls, out = _run(
        tmp_path, [_pr(9, labels=(LABEL, RETRIED), state="BLOCKED", checks=[_check("test", "FAILURE", run=77)])]
    )
    assert calls == []
    assert "GitHub would not re-run its failed checks on sha9" in out
    assert "still failing after one retry" not in out


def test_failing_status_context_without_a_run_is_skipped(tmp_path: Path) -> None:
    context = {"__typename": "StatusContext", "context": "ext", "state": "ERROR", "targetUrl": "https://ci.example/1"}
    calls, out = _run(tmp_path, [_pr(9, state="BLOCKED", checks=[context])])
    assert calls == []
    assert "not Actions runs" in out


def test_a_failed_arm_stops_the_tick(tmp_path: Path) -> None:
    # A failed call may still have armed it; arming the next could leave two armed.
    calls, out = _run(
        tmp_path, [_pr(1), _pr(2)], timelines={1: _timeline(12), 2: _timeline(8)}, fail=("pr merge 1",)
    )
    assert calls == [_arm(1)]
    assert "#1 arm failed" in out


def _arm_refusals(tmp_path: Path) -> list[str]:
    f = tmp_path / "state" / "approvals.arm-refusals"
    return f.read_text().split("\n")[:-1] if f.exists() else []


def test_a_refused_arm_keeps_its_place_at_first(tmp_path: Path) -> None:
    # The wrapper's pre-arm refusal is usually a check still running.
    calls, out = _run(
        tmp_path, [_pr(1), _pr(2)], timelines={1: _timeline(12), 2: _timeline(8)},
        refuse=("pr merge 1",), PR_QUEUE_ARM_REFUSAL_EXIT="2",
    )
    assert calls == [_arm(1)]
    assert "#1 arm refused before reaching GitHub (1 of 12 on sha1)" in out
    assert _arm_refusals(tmp_path) == ["1 sha1"]


def _seed_refusals(tmp_path: Path, line: str, count: int) -> None:
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    (state / "approvals.arm-refusals").write_text(f"{line}\n" * count)


def test_a_head_refused_tick_after_tick_stops_holding_the_queue(tmp_path: Path) -> None:
    # One stale check on a head held nine labelled PRs for 31 hours (2026-11-26).
    _seed_refusals(tmp_path, "1 sha1", 11)
    calls, out = _run(
        tmp_path, [_pr(1), _pr(2)], timelines={1: _timeline(12), 2: _timeline(8)},
        refuse=("pr merge 1",), PR_QUEUE_ARM_REFUSAL_EXIT="2", PR_QUEUE_NOTIFY="0",
    )
    # Still tried first, then the next PR is armed in the same tick.
    assert calls == [_arm(1), _arm(2)]
    assert "#1 arm refused before reaching GitHub (12 times on sha1); no longer holding the queue" in out


def test_a_long_refused_head_arms_by_itself_once_its_checks_recover(tmp_path: Path) -> None:
    # Re-running the stuck job does not change the head; nothing has to clear the count.
    _seed_refusals(tmp_path, "1 sha1", 40)
    calls, _ = _run(
        tmp_path, [_pr(1), _pr(2)], timelines={1: _timeline(12), 2: _timeline(8)}, PR_QUEUE_ARM_REFUSAL_EXIT="2",
    )
    assert calls == [_arm(1)]
    assert _arm_refusals(tmp_path) == []


def test_an_ordinary_failed_arm_clears_the_refusal_count(tmp_path: Path) -> None:
    _seed_refusals(tmp_path, "1 sha1", 11)
    calls, out = _run(
        tmp_path, [_pr(1), _pr(2)], timelines={1: _timeline(12), 2: _timeline(8)},
        fail=("pr merge 1",), PR_QUEUE_ARM_REFUSAL_EXIT="2",
    )
    assert calls == [_arm(1)]
    assert "#1 arm failed" in out
    assert _arm_refusals(tmp_path) == []


def test_refusals_on_an_older_head_do_not_count(tmp_path: Path) -> None:
    _seed_refusals(tmp_path, "1 old", 30)
    calls, out = _run(
        tmp_path, [_pr(1), _pr(2)], timelines={1: _timeline(12), 2: _timeline(8)},
        refuse=("pr merge 1",), PR_QUEUE_ARM_REFUSAL_EXIT="2",
    )
    assert calls == [_arm(1)]
    assert "(1 of 12 on sha1)" in out


def test_an_unreadable_refusal_record_holds_rather_than_skips(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    (state / "approvals.arm-refusals").mkdir()  # not a file: nothing can be read or written
    calls, out = _run(
        tmp_path, [_pr(1), _pr(2)], timelines={1: _timeline(12), 2: _timeline(8)},
        refuse=("pr merge 1",), PR_QUEUE_ARM_REFUSAL_EXIT="2",
    )
    assert calls == [_arm(1)]
    assert "the refusal could not be recorded" in out
    assert "of 12 on sha1" not in out


def test_an_unwritable_record_holds_even_past_the_threshold(tmp_path: Path) -> None:
    _seed_refusals(tmp_path, "1 sha1", 12)
    record = tmp_path / "state" / "approvals.arm-refusals"
    record.chmod(0o444)
    try:
        calls, out = _run(
            tmp_path, [_pr(1), _pr(2)], timelines={1: _timeline(12), 2: _timeline(8)},
            refuse=("pr merge 1",), PR_QUEUE_ARM_REFUSAL_EXIT="2",
        )
    finally:
        record.chmod(0o644)
    assert calls == [_arm(1)]
    assert "the refusal could not be recorded" in out


def test_without_the_refusal_exit_a_wrapper_refusal_is_an_ordinary_failed_arm(tmp_path: Path) -> None:
    calls, out = _run(
        tmp_path, [_pr(1), _pr(2)], timelines={1: _timeline(12), 2: _timeline(8)}, refuse=("pr merge 1",),
    )
    assert calls == [_arm(1)]
    assert "#1 arm failed" in out
    assert _arm_refusals(tmp_path) == []


def _arm_failures(tmp_path: Path) -> list[str]:
    f = tmp_path / "state" / "approvals.arm-failures"
    return f.read_text().split("\n")[:-1] if f.exists() else []


def _seed_arm_failures(tmp_path: Path, line: str, count: int) -> None:
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    (state / "approvals.arm-failures").write_text(f"{line}\n" * count)


def test_arm_failures_hold_at_first_then_yield_with_github_error_notice(tmp_path: Path) -> None:
    timelines = {1: _timeline(12), 2: _timeline(8)}
    obs = tmp_path / "obs.jsonl"
    calls, out = _run(
        tmp_path, [_pr(1), _pr(2)], timelines=timelines, fail=("pr merge 1",), PR_QUEUE_NOTIFY="1",
    )
    assert calls == [_arm(1)]
    assert "(1 of 12 on sha1)" in out
    assert _notices(calls) == []
    assert _arm_failures(tmp_path) == ["1 sha1"]

    _seed_arm_failures(tmp_path, "1 sha1", 11)
    calls, out = _run(
        tmp_path, [_pr(1), _pr(2)], timelines=timelines, fail=("pr merge 1",),
        PR_QUEUE_NOTIFY="1", PR_QUEUE_OBSERVATIONS_FILE=str(obs),
    )
    assert _arm(1) in calls and _arm(2) in calls
    assert "#1 arm failed (12 times on sha1); no longer holding the queue" in out
    notices = _notices(calls)
    assert len(notices) == 1
    assert "arm-failed sha1" in notices[0]
    assert "fake gh refused: pr merge 1" in notices[0]
    _, rows = _read_obs(obs)
    assert any(r["pr_number"] == 1 and r["category"] == "automation_broken" and r["reason_key"] == "arm-failed" for r in rows)


def test_arm_failures_clear_on_success_refusal_or_new_head(tmp_path: Path) -> None:
    timelines = {1: _timeline(12), 2: _timeline(8)}
    _seed_arm_failures(tmp_path, "1 old", 20)
    calls, out = _run(tmp_path, [_pr(1), _pr(2)], timelines=timelines, fail=("pr merge 1",))
    assert calls == [_arm(1)] and "(1 of 12 on sha1)" in out

    # Pre-arm refusal (wrapper exit 75) clears ordinary arm failures.
    calls, _ = _run(
        tmp_path, [_pr(1), _pr(2)], timelines=timelines,
        refuse=("pr merge 1",), PR_QUEUE_ARM_REFUSAL_EXIT="2",
    )
    assert calls == [_arm(1)]
    assert _arm_failures(tmp_path) == []

    # Recovery on the same head arms and clears arm failures.
    _seed_arm_failures(tmp_path, "1 sha1", 15)
    calls, _ = _run(tmp_path, [_pr(1), _pr(2)], timelines=timelines)
    assert calls == [_arm(1)]
    assert _arm_failures(tmp_path) == []


def test_arm_failures_hold_closed_when_record_unwritable(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    (state / "approvals.arm-failures").mkdir()
    calls, out = _run(
        tmp_path, [_pr(1), _pr(2)], timelines={1: _timeline(12), 2: _timeline(8)}, fail=("pr merge 1",),
    )
    assert calls == [_arm(1)]
    assert "the failure could not be recorded" in out


def test_arm_failure_from_wrapper_base_update_is_not_counted(tmp_path: Path) -> None:
    (tmp_path / "gh").mkdir()
    (tmp_path / "gh" / "arm_base_updated").write_text("pr merge 1\n")
    calls, out = _run(
        tmp_path, [_pr(1), _pr(2)], timelines={1: _timeline(12), 2: _timeline(8)},
        PR_QUEUE_ARM_REFUSAL_EXIT="75",
    )
    assert calls == [_arm(1)]
    assert "#1 arm failed (base updated)" in out
    assert _arm_failures(tmp_path) == []


def test_arm_failure_from_wrapper_pre_arm_error_is_not_counted(tmp_path: Path) -> None:
    # pr-queue-gh.py exits 2 with "[pr-queue] refused: ..." on API read/race errors
    # so transient wrapper failures are not counted as GitHub merge blocks.
    (tmp_path / "gh").mkdir()
    (tmp_path / "gh" / "arm_wrapper_error").write_text("pr merge 1\n")
    calls, out = _run(
        tmp_path, [_pr(1), _pr(2)], timelines={1: _timeline(12), 2: _timeline(8)},
        PR_QUEUE_ARM_REFUSAL_EXIT="75",
    )
    assert calls == [_arm(1)]
    assert "#1 arm failed (wrapper pre-arm error)" in out
    assert _arm_failures(tmp_path) == []


def test_invalid_required_wait_and_arm_failure_tick_knobs_rejected(tmp_path: Path) -> None:
    _, out = _run(tmp_path, [_pr(1)], expect_rc=1, PR_QUEUE_REQUIRED_WAIT_TICKS="0")
    assert "PR_QUEUE_REQUIRED_WAIT_TICKS" in out
    _, out = _run(tmp_path, [_pr(1)], expect_rc=1, PR_QUEUE_ARM_FAILURE_TICKS="1")
    assert "PR_QUEUE_ARM_FAILURE_TICKS" in out


# A required check can be absent from a head altogether — for example,
# `Analyze (...)` when a branch predates the repository's CodeQL workflow or
# its `pull_request` trigger did not run. The fleet runner passes the branch's
# required checks as FLEET_QUEUE_REQUIRED_CHECKS.
REQUIRED = json.dumps(["test", "Analyze (actions)", "Analyze (python)", "license/cla"])
GENERIC_REFUSAL = (
    "not armed: the queue's pre-arm checks have refused this head 12 times, so the PRs behind it are no"
    " longer held. Let running checks finish. If a finished job still appears pending or failed,"
    " inspect its result before retrying it. The queue tries this PR again on every tick."
)


def _head_checks(tmp_path: Path, sha: str, runs: tuple[str, ...] = (), statuses: tuple[str, ...] = ()) -> None:
    d = tmp_path / "gh"
    d.mkdir(exist_ok=True)
    (d / f"checkruns_{sha}.json").write_text(json.dumps(
        {"check_runs": [{"name": r, "started_at": "2026-01-01T00:00:00Z"} for r in runs]}))
    (d / f"status_{sha}.json").write_text(json.dumps(
        {"state": "success", "statuses": [{"context": c, "state": "success"} for c in statuses]}))


def _refused_tick(tmp_path: Path, seeded: int, **env: str) -> tuple[list[str], str]:
    _seed_refusals(tmp_path, "1 sha1", seeded)
    return _run(
        tmp_path, [_pr(1), _pr(2)], timelines={1: _timeline(12), 2: _timeline(8)},
        refuse=("pr merge 1",), PR_QUEUE_ARM_REFUSAL_EXIT="2", PR_QUEUE_NOTIFY="1", **env,
    )


def test_a_required_check_that_never_started_is_named_at_the_grace_tick(tmp_path: Path) -> None:
    _head_checks(tmp_path, "sha1", runs=("test", "review"), statuses=("license/cla",))
    obs_file = tmp_path / "obs.jsonl"
    calls, out = _refused_tick(tmp_path, 2, FLEET_QUEUE_REQUIRED_CHECKS=REQUIRED,
                          PR_QUEUE_OBSERVATIONS_FILE=str(obs_file))
    notices = _notices(calls)
    # Still holding the queue: #2 is not armed behind it.
    assert calls == [_arm(1), *notices] and len(notices) == 1
    assert "(3 of 12 on sha1)" in out
    assert "<!-- pr-queue-notice required-check-absent sha1 -->" in notices[0]
    assert "required checks `Analyze (actions)`, `Analyze (python)` never started on this head" in notices[0]
    assert "`test`" not in notices[0] and "license/cla" not in notices[0]
    assert "CodeQL analysis starts on this head" in notices[0]
    assert "CodeQL default setup" not in notices[0]
    assert "`gh pr update-branch`" in notices[0]
    assert "remove and re-add `approved-to-merge` once checks pass" in notices[0]
    _, obs = _read_obs(obs_file)
    [o1] = [o for o in obs if o["pr_number"] == 1]
    assert (o1["stage"], o1["category"], o1["reason_key"]) == ("queued", "needs_owner", "required-check-absent")
    assert "Analyze (actions), Analyze (python)" in o1["detail"]

    # notify posts once per reason and head: the next refusal adds nothing.
    (tmp_path / "gh" / "comments_1.txt").write_text(
        "<!-- pr-queue-notice required-check-absent sha1 -->\n**Merge queue:** not armed\n")
    calls, out = _refused_tick(tmp_path, 3, FLEET_QUEUE_REQUIRED_CHECKS=REQUIRED)
    assert calls == [_arm(1)]
    assert "(4 of 12 on sha1)" in out

    # A notice during the grace period must not suppress the later handoff.
    calls, _ = _refused_tick(tmp_path, 11, FLEET_QUEUE_REQUIRED_CHECKS=REQUIRED)
    handoff, = _notices(calls)
    assert "arm-refused sha1" in handoff and "required-check-absent sha1" not in handoff
    assert calls == [_arm(1), handoff, _arm(2)]


def test_dependent_job_is_not_missing_while_a_shard_runs(tmp_path: Path) -> None:
    required = json.dumps(["test (3.12)"])
    _head_checks(tmp_path, "sha1")
    runs = tmp_path / "gh" / "checkruns_sha1.json"
    shard = {"name": "test shard (3.14, tests-l-r)", "status": "in_progress", "conclusion": None}
    runs.write_text(json.dumps({"check_runs": [shard]}))
    obs_file = tmp_path / "obs.jsonl"
    calls, out = _refused_tick(tmp_path, 2, FLEET_QUEUE_REQUIRED_CHECKS=required,
                               PR_QUEUE_OBSERVATIONS_FILE=str(obs_file))
    assert calls == [_arm(1)] and "(3 of 12 on sha1)" in out
    assert "never started" not in out
    assert "required-check-absent" not in obs_file.read_text()

    # The aggregate can appear on the same head as soon as the shard finishes.
    done = dict(shard, status="completed", conclusion="success")
    runs.write_text(json.dumps({"check_runs": [done, dict(done, name="test (3.12)")]}))
    calls, _ = _refused_tick(tmp_path, 3, FLEET_QUEUE_REQUIRED_CHECKS=required)
    assert calls == [_arm(1)]

    # A stale progress flag with a terminal result must not hide a real omission.
    runs.write_text(json.dumps({"check_runs": [dict(shard, conclusion="success")]}))
    calls, _ = _refused_tick(tmp_path, 4, FLEET_QUEUE_REQUIRED_CHECKS=required)
    notice, = _notices(calls)
    assert "required-check-absent sha1" in notice and "test (3.12)" in notice
    assert "prerequisite" in notice and "empty commit" not in notice


def test_unreadable_history_does_not_claim_an_absence(tmp_path: Path) -> None:
    _head_checks(tmp_path, "sha1", runs=("review",))
    (tmp_path / "gh" / "earlier_sha1.json").write_text('{"incomplete": true}')
    calls, out = _refused_tick(tmp_path, 2, FLEET_QUEUE_REQUIRED_CHECKS=REQUIRED)
    assert calls == [_arm(1)]
    assert "never started" not in out


def test_previous_attempt_counts_as_evidence_that_a_job_started(tmp_path: Path) -> None:
    # A rerun can list a finished shard before its aggregate has been recreated.
    _head_checks(tmp_path, "sha1", runs=("review", "test shard (3.14, tests-l-r)"))
    (tmp_path / "gh" / "earlier_sha1.json").write_text(json.dumps({"check_runs": [
        {"name": "test (3.12)", "status": "completed", "conclusion": "failure"},
    ]}))
    calls, _ = _refused_tick(tmp_path, 2, FLEET_QUEUE_REQUIRED_CHECKS=json.dumps(["test (3.12)"]))
    assert calls == [_arm(1)]
    # A job absent from both attempts still gets the right notice.
    required = json.dumps(["test (3.12)", "Analyze (python)"])
    calls, _ = _refused_tick(tmp_path, 3, FLEET_QUEUE_REQUIRED_CHECKS=required)
    notice, = _notices(calls)
    assert "Analyze (python)" in notice and "test (3.12)" not in notice


def test_pending_status_defers_missing_diagnosis_without_holding_the_queue_forever(tmp_path: Path) -> None:
    _head_checks(tmp_path, "sha1", runs=("review",))
    (tmp_path / "gh" / "status_sha1.json").write_text(json.dumps({
        "statuses": [{"context": "build", "state": "pending"}],
    }))
    calls, out = _refused_tick(tmp_path, 11, FLEET_QUEUE_REQUIRED_CHECKS=REQUIRED)
    notice, = _notices(calls)
    assert calls == [_arm(1), notice, _arm(2)]
    assert "arm-refused sha1" in notice and "never started" not in out
    assert "Let running checks finish" in notice and "re-running that job clears it" not in notice
    assert "empty commit" not in notice

    # Once the shard finishes, a genuine omission needs its own notice,
    # even if the owner has already been told the queue moved on.
    comments = tmp_path / "gh" / "comments_1.txt"
    comments.write_text(notice)
    _head_checks(tmp_path, "sha1", runs=("review", "Analyze (python)", "Analyze (actions)"),
                 statuses=("build", "license/cla"))
    calls, _ = _refused_tick(tmp_path, 12, FLEET_QUEUE_REQUIRED_CHECKS=REQUIRED)
    missing, = _notices(calls)
    assert calls == [_arm(1), missing, _arm(2)]
    assert "required-check-absent sha1" in missing and "arm-refused sha1" not in missing
    assert "required check `test`" in missing and "prerequisite" in missing
    comments.write_text(notice + "\n" + missing)
    calls, _ = _refused_tick(tmp_path, 13, FLEET_QUEUE_REQUIRED_CHECKS=REQUIRED)
    assert calls == [_arm(1), _arm(2)]


def test_mixed_missing_checks_do_not_prescribe_an_empty_commit(tmp_path: Path) -> None:
    _head_checks(tmp_path, "sha1", runs=("review",))
    required = json.dumps(["Analyze (python)", "test (3.12)"])
    calls, _ = _refused_tick(tmp_path, 2, FLEET_QUEUE_REQUIRED_CHECKS=required)
    notice, = _notices(calls)
    assert "`Analyze (python)`" in notice and "`test (3.12)`" in notice
    assert "prerequisite" in notice and "empty commit" not in notice


def test_queued_rollup_defers_the_absence_probe(tmp_path: Path) -> None:
    _head_checks(tmp_path, "sha1")
    _seed_refusals(tmp_path, "1 sha1", 2)
    calls, out = _run(
        tmp_path, [_pr(1, checks=[_check("shard", "", status="QUEUED")]), _pr(2)],
        timelines={1: _timeline(12), 2: _timeline(8)}, refuse=("pr merge 1",),
        PR_QUEUE_ARM_REFUSAL_EXIT="2", PR_QUEUE_NOTIFY="1", FLEET_QUEUE_REQUIRED_CHECKS=REQUIRED,
    )
    assert calls == [_arm(1)] and "(3 of 12 on sha1)" in out
    assert not (tmp_path / "gh" / "status_reads.log").exists()


def test_an_absent_check_is_not_looked_for_before_the_grace_tick(tmp_path: Path) -> None:
    _head_checks(tmp_path, "sha1", runs=("test", "review"))
    calls, out = _refused_tick(tmp_path, 1, FLEET_QUEUE_REQUIRED_CHECKS=REQUIRED)
    assert calls == [_arm(1)]
    assert "(2 of 12 on sha1)" in out
    assert not (tmp_path / "gh" / "status_reads.log").exists()


def test_the_grace_tick_is_configurable(tmp_path: Path) -> None:
    _head_checks(tmp_path, "sha1", runs=("test", "review"))
    calls, _ = _refused_tick(tmp_path, 0, FLEET_QUEUE_REQUIRED_CHECKS=REQUIRED,
                        PR_QUEUE_ARM_ABSENT_CHECK_NOTICE_TICKS="1")
    assert len(_notices(calls)) == 1 and "required-check-absent sha1" in _notices(calls)[0]


def test_the_twelfth_refusal_names_the_absent_checks_instead_of_a_rerun(tmp_path: Path) -> None:
    _head_checks(tmp_path, "sha1", runs=("test", "review"), statuses=("license/cla",))
    obs_file = tmp_path / "obs.jsonl"
    calls, out = _refused_tick(tmp_path, 11, FLEET_QUEUE_REQUIRED_CHECKS=REQUIRED,
                          PR_QUEUE_OBSERVATIONS_FILE=str(obs_file))
    notices = _notices(calls)
    # The queue stops holding as before and arms the next PR.
    assert calls == [_arm(1), *notices, _arm(2)] and len(notices) == 1
    assert "(12 times on sha1); no longer holding the queue" in out
    assert "<!-- pr-queue-notice arm-refused sha1 -->" in notices[0]
    assert "<!-- pr-queue-notice required-check-absent sha1 -->" in notices[0]
    assert "refused this head 12 times, so the PRs behind it are no longer held." in notices[0]
    assert "required checks `Analyze (actions)`, `Analyze (python)` never started on this head" in notices[0]
    assert "re-running that job clears it" not in notices[0]
    _, obs = _read_obs(obs_file)
    [o1] = [o for o in obs if o["pr_number"] == 1]
    assert (o1["category"], o1["reason_key"]) == ("needs_owner", "required-check-absent")
    (tmp_path / "gh" / "comments_1.txt").write_text(notices[0])
    calls, _ = _refused_tick(tmp_path, 12, FLEET_QUEUE_REQUIRED_CHECKS=REQUIRED)
    assert calls == [_arm(1), _arm(2)]


def test_a_refusal_with_every_required_check_present_reads_as_before(tmp_path: Path) -> None:
    _head_checks(tmp_path, "sha1", runs=("test", "review", "Analyze (actions)", "Analyze (python)"),
                 statuses=("license/cla",))
    calls, out = _refused_tick(tmp_path, 5, FLEET_QUEUE_REQUIRED_CHECKS=REQUIRED)
    assert calls == [_arm(1)]
    assert "(6 of 12 on sha1)" in out
    assert (tmp_path / "gh" / "status_reads.log").exists()  # it looked, and found nothing absent
    assert "never started" not in out

    obs_file = tmp_path / "obs.jsonl"
    calls, out = _refused_tick(tmp_path, 11, FLEET_QUEUE_REQUIRED_CHECKS=REQUIRED,
                          PR_QUEUE_OBSERVATIONS_FILE=str(obs_file))
    notices = _notices(calls)
    assert calls == [_arm(1), *notices, _arm(2)] and len(notices) == 1
    assert notices[0].endswith(f"<!-- pr-queue-notice arm-refused sha1 --> **Merge queue:** {GENERIC_REFUSAL}")
    _, obs = _read_obs(obs_file)
    [o1] = [o for o in obs if o["pr_number"] == 1]
    assert (o1["category"], o1["reason_key"]) == ("automation_broken", "arm-refused")


@pytest.mark.parametrize("required", [None, "", "[]", "not json"])
def test_without_a_required_check_list_a_refusal_reads_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, required: str | None
) -> None:
    monkeypatch.delenv("FLEET_QUEUE_REQUIRED_CHECKS", raising=False)
    env = {} if required is None else {"FLEET_QUEUE_REQUIRED_CHECKS": required}
    _head_checks(tmp_path, "sha1", runs=("test", "review"))
    calls, out = _refused_tick(tmp_path, 2, **env)
    assert calls == [_arm(1)]
    assert "(3 of 12 on sha1)" in out
    assert not (tmp_path / "gh" / "status_reads.log").exists()

    calls, out = _refused_tick(tmp_path, 11, **env)
    notices = _notices(calls)
    assert calls == [_arm(1), *notices, _arm(2)] and len(notices) == 1
    assert notices[0].endswith(f"**Merge queue:** {GENERIC_REFUSAL}")


@pytest.mark.parametrize("unreadable", ["checkruns", "status"])
def test_unreadable_head_checks_post_no_absent_check_notice(tmp_path: Path, unreadable: str) -> None:
    # No `review` entry, so the review-run read that shares the check-runs
    # route is not made for this PR.
    _head_checks(tmp_path, "sha1", runs=("test",))
    (tmp_path / "gh" / f"{unreadable}_sha1.fail").write_text("")
    _seed_refusals(tmp_path, "1 sha1", 2)
    calls, out = _run(
        tmp_path, [_pr(1, review=None), _pr(2, review=None)], timelines={1: _timeline(12), 2: _timeline(8)},
        refuse=("pr merge 1",), PR_QUEUE_ARM_REFUSAL_EXIT="2", PR_QUEUE_NOTIFY="1",
        PR_QUEUE_REQUIRED_CHECKS="", FLEET_QUEUE_REQUIRED_CHECKS=REQUIRED,
    )
    assert calls == [_arm(1)]
    assert "(3 of 12 on sha1)" in out


# --- the slot -------------------------------------------------------------------


def test_an_operator_arm_holds_the_queue(tmp_path: Path) -> None:
    calls, _ = _run(tmp_path, [_pr(3, labels=("operator-armed",), armed_min_ago=5, state="BLOCKED"), _pr(4)])
    assert calls == []


def test_an_approved_armed_pr_that_conflicts_is_disarmed_and_the_queue_moves(tmp_path: Path) -> None:
    calls, out = _run(tmp_path, [_pr(3, armed_min_ago=20, mergeable="CONFLICTING"), _pr(4)], arms={3: 20})
    assert calls == ["pr merge 3 -R o/r --disable-auto", _arm(4)]
    assert "#3 armed but CONFLICTING" in out


def test_an_approved_armed_pr_that_failed_on_its_head_is_disarmed(tmp_path: Path) -> None:
    calls, _ = _run(
        tmp_path, [_pr(3, armed_min_ago=20, state="BLOCKED", checks=[_check("test", "FAILURE")]), _pr(4)],
        arms={3: 20},
    )
    assert calls == ["pr merge 3 -R o/r --disable-auto", _arm(4)]


def test_a_script_armed_pr_failed_on_a_stale_head_is_disarmed_and_updated(tmp_path: Path) -> None:
    calls, _ = _run(
        tmp_path, [_pr(3, armed_min_ago=20, state="BEHIND", checks=[_check("test", "FAILURE")]), _pr(4)],
        arms={3: 20},
    )
    # Script-armed and BEHIND: disarmed at once and updated (never armed across a new head).
    assert calls == ["pr merge 3 -R o/r --disable-auto", "api -X PUT repos/o/r/pulls/3/update-branch -f expected_head_sha=sha3"]


def test_a_hand_armed_conflicting_pr_is_disarmed(tmp_path: Path) -> None:
    # The queue owns arming: a hand-arm is disarmed, and the queue moves on.
    calls, _ = _run(tmp_path, [_pr(3, labels=(), armed_min_ago=20, mergeable="CONFLICTING"), _pr(4)])
    assert calls == ["pr merge 3 -R o/r --disable-auto", _arm(4)]


@pytest.mark.parametrize(("parked_check", "reason"), [
    ("review", "review=ACTION_REQUIRED is not passing"),
    ("deploy-approval", "requires action on deploy-approval (ACTION_REQUIRED)"),
])
def test_an_armed_pr_with_an_action_required_check_is_disarmed(tmp_path: Path, parked_check: str, reason: str) -> None:
    pr = _pr(3, armed_min_ago=20, state="BLOCKED",
             checks=[_check("test"), _check(parked_check, "ACTION_REQUIRED")],
             review=None if parked_check == "review" else "SUCCESS")
    calls, out = _run(
        tmp_path, [pr, _pr(4)], arms={3: 20},
    )
    assert calls == ["pr merge 3 -R o/r --disable-auto", _arm(4)]
    assert reason in out


def test_a_stalled_dependabot_holder_emits_attention_and_releases_the_slot(tmp_path: Path) -> None:
    calls, out = _run(
        tmp_path,
        [_pr(3, armed_min_ago=20, state="BLOCKED", author="dependabot[bot]"), _pr(4)],
        arms={3: 20},
        expect_rc=2,
    )
    assert calls == ["pr merge 3 -R o/r --disable-auto", _arm(4)]
    assert "without a visible failing, pending, or parked check" in out
    events = [json.loads(line) for line in (tmp_path / "state" / "approvals.attention.jsonl").read_text().splitlines()]
    assert events == [
        {
            "schema": "unitares.pr_queue_attention.v1",
            "key": "opaque-blocked:3:sha3",
            "observed_at": events[0]["observed_at"],
            "repo": "o/r",
            "base": "master",
            "pr_number": 3,
            "head_sha": "sha3",
            "queue_phase": "blocked",
            "blocker": "opaque_merge_block",
            "merge_state": "BLOCKED",
            "held_minutes": events[0]["held_minutes"],
            "owner_role": "dependency-steward",
            "next_action": "Reconcile the missing GitHub merge requirement or repair this exact head; completion is MERGED or CLOSED.",
            "terminal_state": None,
        }
    ]
    assert events[0]["held_minutes"] >= 19


def test_an_attention_receipt_quarantines_the_same_opaque_head_without_duplicates(tmp_path: Path) -> None:
    _run(
        tmp_path,
        [_pr(3, armed_min_ago=20, state="BLOCKED", author="dependabot[bot]")],
        arms={3: 20},
        expect_rc=2,
    )
    calls, out = _run(
        tmp_path,
        [_pr(3, state="BLOCKED", author="dependabot[bot]")],
        expect_rc=2,
    )
    assert calls == []
    assert "attention receipt is active" in out
    assert len((tmp_path / "state" / "approvals.attention.jsonl").read_text().splitlines()) == 1


def test_opaque_block_notice_preserves_literal_terminal_states(tmp_path: Path) -> None:
    calls, _ = _run(
        tmp_path,
        [_pr(3, armed_min_ago=20, state="BLOCKED", author="dependabot[bot]")],
        arms={3: 20},
        PR_QUEUE_NOTIFY="1",
        expect_rc=2,
    )
    notice = next(call for call in calls if call.startswith("pr comment 3 "))
    assert "completion is GitHub `MERGED` or `CLOSED`" in notice


def test_a_non_bot_opaque_holder_uses_the_conservative_grace(tmp_path: Path) -> None:
    calls, out = _run(
        tmp_path,
        [_pr(3, armed_min_ago=20, state="BLOCKED"), _pr(4)],
        arms={3: 20},
    )
    assert calls == []
    assert "opaque" not in out


def test_a_zero_arming_time_is_not_a_decades_long_hold(tmp_path: Path) -> None:
    pr = _pr(3, armed_min_ago=5, state="BLOCKED")
    pr["autoMergeRequest"]["enabledAt"] = "0001-01-01T00:00:00Z"
    _, out = _run(tmp_path, [pr])
    assert "held the queue" not in out


def test_a_failed_disarm_stops_the_tick(tmp_path: Path) -> None:
    calls, _ = _run(
        tmp_path, [_pr(3, armed_min_ago=20, mergeable="CONFLICTING"), _pr(4)], fail=("--disable-auto",), arms={3: 20}
    )
    assert calls == ["pr merge 3 -R o/r --disable-auto"]


def test_behind_holder_is_left_to_github_inside_the_grace(tmp_path: Path) -> None:
    calls, _ = _run(tmp_path, [_pr(3, labels=(LABEL, "operator-armed"), armed_min_ago=30, state="BEHIND")], base_idle_min=1)
    assert calls == []


def test_grace_counts_from_the_arming_when_that_is_later(tmp_path: Path) -> None:
    # Armed a minute ago against a base that has been still for an hour.
    calls, _ = _run(tmp_path, [_pr(3, labels=(LABEL, "operator-armed"), armed_min_ago=1, state="BEHIND")], base_idle_min=60)
    assert calls == []


def test_behind_holder_is_updated_once_both_have_sat_idle(tmp_path: Path) -> None:
    calls, _ = _run(tmp_path, [_pr(3, labels=(LABEL, "operator-armed"), armed_min_ago=30, state="BEHIND"), _pr(4)], base_idle_min=20)
    assert calls == ["api -X PUT repos/o/r/pulls/3/update-branch -f expected_head_sha=sha3"]


def test_a_long_hold_is_logged(tmp_path: Path) -> None:
    _, out = _run(tmp_path, [_pr(3, labels=(LABEL, "operator-armed"), armed_min_ago=120, state="BLOCKED")])
    assert "#3 has held the queue for 12" in out


# --- the approved head ------------------------------------------------------------


def test_first_sight_pins_the_head_and_arms_that_head(tmp_path: Path) -> None:
    calls, _ = _run(tmp_path, [_pr(1, head="aaa")])
    assert calls == [_arm(1, "aaa")]
    pins = (tmp_path / "state" / "approvals").read_text().split()
    assert pins[:2] == ["1", "aaa"] and len(pins) == 4


def _files(*entries: tuple) -> dict:
    return {"files": [dict(zip(("filename", "status", "sha", "patch"), e)) for e in entries]}


CHANGE_A = _files(("f", "modified", "blob1", "@@ -1,3 +1,3 @@ def g():\n ctx\n-old\n+new"))
# The same change after a clean base update: new blob id, line numbers, and a
# context line that master changed nearby.
CHANGE_A_REBASED = _files(("f", "modified", "blob9", "@@ -40,3 +40,3 @@ def h():\n ctx2\n-old\n+new"))
CHANGE_B = _files(("f", "modified", "blob2", "@@ -1,3 +1,4 @@ def g():\n ctx\n-old\n+new\n+sneaky"))
BINARY_A = _files(("logo.png", "modified", "blobA", None))
BINARY_B = _files(("logo.png", "modified", "blobB", None))


def _two_ticks(tmp_path: Path, first: dict, second: dict | None):
    # Tick 1: #3 (hand-armed) holds the slot, so #1 is only pinned at aaa.
    tl = _timeline(10, 20)
    _run(tmp_path, [_pr(3, labels=(), armed_min_ago=5, state="BLOCKED"), _pr(1, head="aaa")],
         timelines={1: tl}, compares={"aaa": first})
    # Tick 2: the slot is free and #1's head has moved to bbb.
    return _run(tmp_path, [_pr(1, head="bbb")], timelines={1: tl}, compares={"aaa": first, "bbb": second})


def test_a_clean_base_update_keeps_the_approval(tmp_path: Path) -> None:
    calls, _ = _two_ticks(tmp_path, CHANGE_A, CHANGE_A_REBASED)
    assert calls == [_arm(1, "bbb")]


def test_a_changed_diff_makes_the_approval_stale(tmp_path: Path) -> None:
    # Whatever the new commit claims to be (committer "GitHub", "Merge branch"
    # subject), the change it carries is not the one approved.
    calls, out = _two_ticks(tmp_path, CHANGE_A, CHANGE_B)
    assert calls == []
    assert "#1 changed since its approval at aaa" in out


def test_a_changed_binary_file_makes_the_approval_stale(tmp_path: Path) -> None:
    # A binary diff has no patch; its content identity is the blob SHA.
    calls, _ = _two_ticks(tmp_path, BINARY_A, BINARY_B)
    assert calls == []


def test_the_fingerprint_is_read_at_the_captured_head(tmp_path: Path) -> None:
    # Never the PR's current ref, which can move between the list and the read.
    _run(tmp_path, [_pr(1, head="aaa")])
    reads = (tmp_path / "gh" / "compares.log").read_text().split()
    assert reads and set(reads) == {"repos/o/r/compare/master...aaa"}


def test_a_compare_that_may_be_truncated_approves_nothing(tmp_path: Path) -> None:
    many = _files(*[(f"f{i}", "modified", f"b{i}", "+x") for i in range(300)])
    calls, out = _run(tmp_path, [_pr(1, head="aaa")], compares={"aaa": many})
    assert calls == []
    assert "cannot record what was approved" in out


def _armed_then_moved(tmp_path: Path, second: dict | None, timeline_fails: tuple[int, ...] = ()):
    # Tick 1 arms #3 at aaa; tick 2 sees it still armed, head now bbb.
    tl = _timeline(10, 20)
    first_calls, _ = _run(tmp_path, [_pr(3, head="aaa")], timelines={3: tl}, compares={"aaa": CHANGE_A})
    assert first_calls == [_arm(3, "aaa")]
    return _run(
        tmp_path,
        # Armed moments ago, by tick 1: GitHub's arming time matches the record.
        [_pr(3, head="bbb", armed_min_ago=0.3, state="BLOCKED"), _pr(4)],
        timelines={3: tl, 4: _timeline(8, 20)},
        compares={"aaa": CHANGE_A, "bbb": second},
        timeline_fails=timeline_fails,
    )


def test_a_push_to_an_armed_pr_disarms_it(tmp_path: Path) -> None:
    # --match-head-commit binds only the arming; a later push would merge.
    calls, out = _armed_then_moved(tmp_path, CHANGE_B)
    assert calls == ["pr merge 3 -R o/r --disable-auto", _arm(4)]
    assert "#3 armed but its head changed since the approval" in out


def test_a_base_update_to_an_armed_pr_keeps_it_armed(tmp_path: Path) -> None:
    calls, _ = _armed_then_moved(tmp_path, CHANGE_A_REBASED)
    assert calls == []


def test_an_armed_pr_whose_new_head_cannot_be_read_is_disarmed(tmp_path: Path) -> None:
    calls, _ = _armed_then_moved(tmp_path, None)
    assert calls[0] == "pr merge 3 -R o/r --disable-auto"


def test_an_unreadable_timeline_disarms_rather_than_trusting_a_moved_head(tmp_path: Path) -> None:
    calls, _ = _armed_then_moved(tmp_path, CHANGE_B, timeline_fails=(3,))
    assert calls[0] == "pr merge 3 -R o/r --disable-auto"


def test_an_armed_labelled_pr_the_queue_did_not_arm_is_disarmed(tmp_path: Path) -> None:
    # Armed by hand after labelling: not the queue's arm, so disarmed; its label stays.
    calls, _ = _run(tmp_path, [_pr(3, head="bbb", armed_min_ago=3, state="BLOCKED"), _pr(4)])
    assert calls == ["pr merge 3 -R o/r --disable-auto", _arm(4)]


def test_an_unreadable_diff_after_the_head_moved_approves_nothing(tmp_path: Path) -> None:
    calls, out = _two_ticks(tmp_path, CHANGE_A, None)
    assert calls == []
    assert "diff unreadable" in out


def test_an_unreadable_diff_at_first_sight_records_nothing(tmp_path: Path) -> None:
    calls, out = _run(tmp_path, [_pr(1, head="aaa")], compares={"aaa": None})
    assert calls == []
    assert "cannot record what was approved" in out
    assert not (tmp_path / "state" / "approvals").exists()


def test_a_reapplied_label_pins_the_new_head(tmp_path: Path) -> None:
    _two_ticks(tmp_path, CHANGE_A, CHANGE_B)  # stale after the change
    # The maintainer re-applies the label: a newer label event pins afresh.
    calls, _ = _run(tmp_path, [_pr(1, head="bbb")], timelines={1: _timeline(2, 20)}, compares={"bbb": CHANGE_B})
    assert calls == [_arm(1, "bbb")]


def test_an_old_label_with_no_pin_must_be_reapplied(tmp_path: Path) -> None:
    # The script was down, or its state was lost: the label no longer says
    # which head was approved.
    calls, out = _run(tmp_path, [_pr(1)], timelines={1: _timeline(60, 120)})
    assert calls == []
    assert "was never pinned and is 60m old" in out
    assert not (tmp_path / "state" / "approvals").exists()


def test_an_unreadable_state_file_approves_nothing(tmp_path: Path) -> None:
    state = tmp_path / "state" / "approvals"
    state.mkdir(parents=True)  # a directory: exists, but awk cannot read it as a file
    calls, out = _run(tmp_path, [_pr(1)])
    assert calls == []
    assert "approval state unreadable" in out


def test_a_label_is_pinned_even_while_another_pr_holds_the_slot(tmp_path: Path) -> None:
    calls, _ = _run(tmp_path, [_pr(3, labels=("operator-armed",), armed_min_ago=30, state="BLOCKED"), _pr(4, head="eee")])
    assert calls == []
    assert (tmp_path / "state" / "approvals").read_text().split()[:2] == ["4", "eee"]


def test_dry_run_records_no_pin(tmp_path: Path) -> None:
    _run(tmp_path, [_pr(1)], PR_QUEUE_DRY_RUN="1")
    assert not (tmp_path / "state" / "approvals").exists()


# --- plumbing -------------------------------------------------------------------


def test_dry_run_mutates_nothing(tmp_path: Path) -> None:
    calls, out = _run(tmp_path, [_pr(10)], PR_QUEUE_DRY_RUN="1")
    assert calls == []
    assert "dry-run: gh pr merge 10" in out


def test_gh_list_failure_does_nothing(tmp_path: Path) -> None:
    d = tmp_path / "gh"
    d.mkdir()
    gh = d / "gh"
    gh.write_text('#!/usr/bin/env bash\n[ "$1 $2" = "pr list" ] && exit 1\necho "$*" >> "$FAKE_GH_DIR/calls.log"\n')
    gh.chmod(0o755)
    (d / "calls.log").write_text("")
    result = subprocess.run(
        ["bash", str(SCRIPT)],
        env={**os.environ, "PATH": f"{d}{os.pathsep}{os.environ['PATH']}", "FAKE_GH_DIR": str(d)},
        text=True,
        capture_output=True,
        check=False,
    )
    assert result.returncode == 1
    mutations = [c for c in (d / "calls.log").read_text().splitlines()
                 if c.startswith(("pr merge", "pr edit", "pr comment", "pr update-branch", "api -X PUT", "run rerun"))]
    assert mutations == []


# --- withdrawn approval -------------------------------------------------------


def test_removing_the_label_from_a_pr_the_script_armed_disarms_it(tmp_path: Path) -> None:
    first, _ = _run(tmp_path, [_pr(3, head="aaa")])
    assert first == [_arm(3, "aaa")]
    calls, out = _run(tmp_path, [_pr(3, labels=(), head="aaa", armed_min_ago=0.2, state="BLOCKED"), _pr(4)])
    assert calls == ["pr merge 3 -R o/r --disable-auto", _arm(4)]
    assert "#3 armed but its approved-to-merge label was removed" in out


def test_a_pr_the_maintainer_rearmed_by_hand_later_is_left_alone(tmp_path: Path) -> None:
    arms = tmp_path / "state" / "approvals.arms"
    arms.parent.mkdir(parents=True)
    arms.write_text("3 2020-01-01T00:00:00Z\n")  # the script's arm, long ago
    calls, _ = _run(tmp_path, [_pr(3, labels=("operator-armed",), armed_min_ago=5, state="BLOCKED"), _pr(4)])
    assert calls == []  # holds the slot as a hand-armed PR


def test_a_dry_run_records_no_arm(tmp_path: Path) -> None:
    _run(tmp_path, [_pr(3)], PR_QUEUE_DRY_RUN="1")
    assert not (tmp_path / "state" / "approvals.arms").exists()


def test_a_labelled_pr_armed_by_hand_is_disarmed(tmp_path: Path) -> None:
    # Labelled, but the maintainer armed it: no recorded arm, so it is theirs.
    calls, _ = _run(tmp_path, [_pr(3, armed_min_ago=20, mergeable="CONFLICTING"), _pr(4)])
    assert calls == ["pr merge 3 -R o/r --disable-auto", _arm(4)]


def test_an_arm_that_cannot_be_recorded_is_rolled_back(tmp_path: Path) -> None:
    (tmp_path / "state" / "approvals.arms").mkdir(parents=True)  # unwritable as a file
    calls, out = _run(tmp_path, [_pr(1, head="aaa")])
    assert calls == [_arm(1, "aaa"), "pr merge 1 -R o/r --disable-auto"]
    assert "could not be recorded" in out



# --- the review gate ------------------------------------------------------------


@pytest.mark.parametrize("state", ["NEUTRAL", "FAILURE", "ACTION_REQUIRED"])
def test_a_pr_whose_review_did_not_pass_is_not_armed(tmp_path: Path, state: str) -> None:
    # NEUTRAL is the review gate's "unreviewed"; review is not a required check,
    # so without this an agent's label would merge an unreviewed PR.
    calls, _ = _run(tmp_path, [_pr(1, review=None, checks=[_check("test"), _check("review", state, run=5)]), _pr(2)],
                      timelines={1: _timeline(12), 2: _timeline(8)})
    assert _arm(1) not in calls and calls[-1] == _arm(2)


def test_a_pr_with_no_review_check_yet_holds_the_order(tmp_path: Path) -> None:
    calls, out = _run(tmp_path, [_pr(1, review=None), _pr(2)], timelines={1: _timeline(12), 2: _timeline(8)})
    assert calls == []
    assert "#1 waiting on review=MISSING" in out


def test_a_pending_review_holds_the_order(tmp_path: Path) -> None:
    pending = _pr(1, review=None, checks=[_check("review", "", status="IN_PROGRESS")])
    calls, out = _run(tmp_path, [pending, _pr(2)], timelines={1: _timeline(12), 2: _timeline(8)})
    assert calls == []
    assert "review=PENDING" in out


@pytest.mark.parametrize("checks", [[], [_check("review", "", status="QUEUED")]])
def test_required_wait_yields_then_recovers_in_order(tmp_path: Path, checks: list[dict]) -> None:
    timelines = {1: _timeline(12), 2: _timeline(8)}
    waiting = [_pr(1, review=None, checks=checks), _pr(2)]
    for _ in range(5):
        assert _run(tmp_path, waiting, timelines=timelines)[0] == []
    obs = tmp_path / "obs.jsonl"
    for _ in range(2):
        calls, out = _run(tmp_path, waiting, timelines=timelines, PR_QUEUE_OBSERVATIONS_FILE=str(obs))
        assert any(json.loads(line).get("reason_key") == "required-wait" for line in obs.read_text().splitlines())
        assert calls == [_arm(2)]
        assert "trying next PR" in out
    assert _run(tmp_path, [_pr(1), _pr(2)], timelines=timelines)[0] == [_arm(1)]
    assert _run(tmp_path, waiting, timelines=timelines)[0] == []


@pytest.mark.parametrize("renew", ["head", "label", "retry", "parked"])
def test_required_wait_is_scoped_to_approval_and_head(tmp_path: Path, renew: str) -> None:
    timelines = {1: _timeline(12), 2: _timeline(8)}
    compares = {"aaa": CHANGE_A, "bbb": CHANGE_A_REBASED}
    waiting = [_pr(1, head="aaa", review=None), _pr(2)]
    journal = tmp_path / "state" / "approvals.unreadable"
    journal.parent.mkdir()
    journal.write_text(f"required-wait-1 aaa:{timelines[1][-1]['created_at']}\n" * 5)
    if renew in ("retry", "parked"):
        state = "FAILURE" if renew == "retry" else "ACTION_REQUIRED"
        _run(tmp_path, [_pr(1, head="aaa", review=state)], timelines=timelines, compares=compares)
    else:
        if renew == "label":
            timelines[1] = _timeline(10)
        else:
            waiting[0] = _pr(1, head="bbb", review=None)
        calls, out = _run(tmp_path, waiting, timelines=timelines, compares=compares)
        assert calls == [] and "#1 waiting on review=MISSING" in out
    waiting[0] = _pr(1, head="aaa", review=None)
    calls, out = _run(tmp_path, waiting, timelines=timelines, compares=compares)
    assert calls == [] and "#1 waiting on review=MISSING" in out


def test_behind_failure_does_not_reset_an_unrelated_required_wait(tmp_path: Path) -> None:
    timelines = {1: _timeline(12), 2: _timeline(8)}
    journal = tmp_path / "state" / "approvals.unreadable"
    journal.parent.mkdir()
    journal.write_text(f"required-wait-1 sha1:{timelines[1][-1]['created_at']}\n" * 5)
    behind = _pr(1, state="BEHIND", review=None, checks=[_check("test", "FAILURE")])
    calls, out = _run(tmp_path, [behind, _pr(2)], timelines=timelines)
    assert "review=MISSING after 6 observations" in out
    assert calls == [_arm(2)]


def test_required_wait_holds_on_journal_error(tmp_path: Path) -> None:
    (tmp_path / "state" / "approvals.unreadable").mkdir(parents=True)
    calls, out = _run(tmp_path, [_pr(1, review=None), _pr(2)], timelines={1: _timeline(12), 2: _timeline(8)})
    assert calls == [] and "could not record" in out


def test_missing_review_on_second_family_path_posts_one_notice_and_yields(tmp_path: Path) -> None:
    _review_policy(tmp_path, "src/oauth_provider.py")
    timelines = {1: _timeline(12), 2: _timeline(8)}
    auth_compare = {"files": [{"filename": "src/oauth_provider.py", "status": "modified", "sha": "b1", "patch": "@@ -1 +1 @@\n+x"}]}
    prs = [_pr(1, review=None, checks=[_check("test")]), _pr(2)]
    for _ in range(5):
        calls, _ = _run(
            tmp_path, prs, timelines=timelines, compares={"sha1": auth_compare},
            PR_QUEUE_REQUIRED_CHECKS="", PR_QUEUE_NOTIFY="1",
        )
        assert calls == []
    calls, out = _run(
        tmp_path, prs, timelines=timelines, compares={"sha1": auth_compare},
        PR_QUEUE_REQUIRED_CHECKS="", PR_QUEUE_NOTIFY="1",
    )
    assert _arm(2) in calls
    assert "still waiting on review=MISSING" in out
    notices = _notices(calls)
    assert len(notices) == 1
    assert "required-missing sha1" in notices[0]
    assert "review=MISSING" in notices[0]
    assert "review-gate" in notices[0]

    # A pending check that actually started yields without posting a missing notice.
    pending_dir = tmp_path / "pending"
    pending_dir.mkdir()
    journal = pending_dir / "state" / "approvals.unreadable"
    journal.parent.mkdir()
    journal.write_text(f"required-wait-1 sha1:{timelines[1][-1]['created_at']}\n" * 5)
    calls, _ = _run(
        pending_dir, [_pr(1, review=None, checks=[_check("review", "", status="QUEUED")]), _pr(2)],
        timelines=timelines, PR_QUEUE_NOTIFY="1",
    )
    assert calls == [_arm(2)]
    assert _notices(calls) == []


def test_review_is_advisory_by_default(tmp_path: Path) -> None:
    # Empty PR_QUEUE_REQUIRED_CHECKS (the script's default): an unreviewed
    # (NEUTRAL) PR is still armed.
    pr = _pr(1, review=None, checks=[_check("test"), _check("review", "NEUTRAL", run=5)])
    calls, _ = _run(tmp_path, [pr], PR_QUEUE_REQUIRED_CHECKS="")
    assert calls == [_arm(1)]


def test_review_action_required_still_holds_by_default(tmp_path: Path) -> None:
    # Undisposed findings, or a sensitive diff with one family of two, post
    # `review` as ACTION_REQUIRED; the default still parks that PR.
    pr = _pr(1, review=None, checks=[_check("test"), _check("review", "ACTION_REQUIRED", run=5)])
    calls, out = _run(tmp_path, [pr, _pr(2)], timelines={1: _timeline(12), 2: _timeline(8)},
                      PR_QUEUE_REQUIRED_CHECKS="")
    assert _arm(1) not in calls and calls[-1] == _arm(2)
    assert "#1 requires action on review (ACTION_REQUIRED); skipped" in out


@pytest.mark.parametrize("case", ["fork", "operator-only", "manifest-missing", "behind", "armed-behind"])
def test_safety_holds_do_not_depend_on_the_review_gate(tmp_path: Path, case: str) -> None:
    # The same holds as with PR_QUEUE_REQUIRED_CHECKS=review, under the default.
    env: dict = {"PR_QUEUE_REQUIRED_CHECKS": ""}
    kw: dict = {}
    if case == "fork":
        prs, expected = [_pr(1, fork=True)], []
    elif case == "operator-only":
        prs, expected = [_pr(1, labels=(LABEL, "governance-sensitive"))], []
    elif case == "manifest-missing":
        prs, expected = [_pr(1)], []
        env["PR_QUEUE_SENSITIVITY_MANIFEST"] = str(tmp_path / "gone.tsv")
    elif case == "behind":  # updated first, never armed on the stale head
        prs, expected = [_pr(1, state="BEHIND")], ["api -X PUT repos/o/r/pulls/1/update-branch -f expected_head_sha=sha1"]
    else:  # a queue arm seen BEHIND is disarmed before the update
        prs = [_pr(3, armed_min_ago=30, state="BEHIND")]
        expected = ["pr merge 3 -R o/r --disable-auto", "api -X PUT repos/o/r/pulls/3/update-branch -f expected_head_sha=sha3"]
        kw = {"base_idle_min": 0, "arms": {3: 30}}
    calls, _ = _run(tmp_path, prs, **kw, **env)
    assert calls == expected


def test_required_checks_are_configurable(tmp_path: Path) -> None:
    calls, _ = _run(tmp_path, [_pr(1, review=None)], PR_QUEUE_REQUIRED_CHECKS="")
    assert calls == [_arm(1)]


@pytest.mark.parametrize("state", ["NEUTRAL", "FAILURE"])
def test_a_script_armed_pr_whose_review_stops_passing_is_disarmed(tmp_path: Path, state: str) -> None:
    pr = _pr(3, review=None, armed_min_ago=20, state="BLOCKED", checks=[_check("test"), _check("review", state, run=5)])
    calls, out = _run(tmp_path, [pr, _pr(4)], arms={3: 20})
    assert calls == ["pr merge 3 -R o/r --disable-auto", _arm(4)]
    assert f"review={state} is not passing" in out


@pytest.mark.parametrize("checks", [[_check("test")], [_check("test"), _check("review", "", status="IN_PROGRESS")]])
def test_a_review_not_yet_passing_disarms_but_keeps_the_pr_first(tmp_path: Path, checks: list) -> None:
    # For about a minute after GitHub updates the branch, review is missing or
    # pending. Disarm (review is not branch-protected), but arm nothing else.
    pr = _pr(3, review=None, armed_min_ago=20, state="BLOCKED", checks=checks)
    calls, out = _run(tmp_path, [pr, _pr(4)], arms={3: 20})
    assert calls == ["pr merge 3 -R o/r --disable-auto"]
    assert "nothing else armed this tick" in out


def test_a_hand_armed_pr_whose_review_stops_passing_is_disarmed(tmp_path: Path) -> None:
    pr = _pr(3, review=None, armed_min_ago=20, state="BLOCKED", checks=[_check("review", "NEUTRAL")])
    calls, _ = _run(tmp_path, [pr, _pr(4)])
    assert calls == ["pr merge 3 -R o/r --disable-auto", _arm(4)]



def test_an_up_to_date_pr_is_only_armed(tmp_path: Path) -> None:
    calls, _ = _run(tmp_path, [_pr(1, state="BLOCKED")])
    assert calls == [_arm(1)]


# --- update before arming ---------------------------------------------------------


def test_a_behind_head_of_queue_is_updated_unarmed_and_keeps_its_place(tmp_path: Path) -> None:
    # Arming first would leave auto-merge on across a head nothing has checked.
    calls, out = _run(tmp_path, [_pr(1, state="BEHIND"), _pr(2, state="BLOCKED")],
                      timelines={1: _timeline(12), 2: _timeline(8)})
    assert calls == ["api -X PUT repos/o/r/pulls/1/update-branch -f expected_head_sha=sha1"]
    assert "#1 updating before arming" in out


def test_failed_on_a_behind_head_is_updated_for_a_fresh_run(tmp_path: Path) -> None:
    calls, _ = _run(tmp_path, [_pr(9, state="BEHIND", checks=[_check("test", "FAILURE")])])
    assert calls == ["api -X PUT repos/o/r/pulls/9/update-branch -f expected_head_sha=sha9"]


def test_retried_failed_on_a_behind_head_stays_skipped_so_later_prs_proceed(tmp_path: Path) -> None:
    # Regression (#3421/#3423/#3438/#3442/#3449/#3463): once a PR already spent
    # merge-retried and still fails, subsequent master merges move it back to
    # BEHIND; keep skipping it instead of churning update-branch on every merge.
    calls, out = _run(
        tmp_path,
        [
            _pr(9, state="BEHIND", labels=(LABEL, RETRIED), checks=[_check("smoke", "FAILURE")]),
            _pr(10, state="CLEAN", head="bbb"),
        ],
        timelines={9: _timeline(12), 10: _timeline(8)},
    )
    assert calls == [_arm(10, "bbb")]
    assert "#9: 1 check(s) still failing after one retry; skipped until merge-retried is removed" in out


def test_retried_behind_head_whose_checks_passed_still_updates(tmp_path: Path) -> None:
    calls, _ = _run(
        tmp_path,
        [_pr(9, state="BEHIND", labels=(LABEL, RETRIED), checks=[_check("smoke", "SUCCESS")])],
    )
    assert calls == [f"pr edit 9 -R o/r --remove-label {RETRIED}", "api -X PUT repos/o/r/pulls/9/update-branch -f expected_head_sha=sha9"]


def test_head_change_after_retried_head_clears_stale_marker_and_recovers(tmp_path: Path) -> None:
    tl = _timeline(10, 20)
    compares = {"aaa": CHANGE_A, "bbb": CHANGE_A_REBASED}
    # Tick 1: head aaa fails and gets retried (records aaa in .retried).
    calls1, _ = _run(
        tmp_path,
        [_pr(9, head="aaa", state="BLOCKED", checks=[_check("smoke", "FAILURE", run=77)])],
        timelines={9: tl},
        compares=compares,
    )
    assert calls1 == [f"pr edit 9 -R o/r --add-label {RETRIED}", "run rerun 77 --failed -R o/r"]

    # Tick 2: PR moved cleanly to head bbb while merge-retried stayed on it; bbb fails while BEHIND.
    # Because merge-retried belonged to aaa, the queue clears the stale marker and updates bbb.
    calls2, _ = _run(
        tmp_path,
        [_pr(9, head="bbb", state="BEHIND", labels=(LABEL, RETRIED), checks=[_check("smoke", "FAILURE", run=88)])],
        timelines={9: tl},
        compares=compares,
    )
    assert calls2 == [f"pr edit 9 -R o/r --remove-label {RETRIED}", "api -X PUT repos/o/r/pulls/9/update-branch -f expected_head_sha=bbb"]


def test_preexisting_retried_label_records_head_and_clears_on_advance(tmp_path: Path) -> None:
    tl = _timeline(10, 20)
    compares = {"aaa": CHANGE_A, "bbb": CHANGE_A_REBASED}
    # Tick 1: pre-existing merge-retried on aaa is skipped and records aaa.
    calls1, _ = _run(
        tmp_path,
        [_pr(9, head="aaa", state="BLOCKED", labels=(LABEL, RETRIED), checks=[_check("smoke", "FAILURE", run=77)])],
        timelines={9: tl},
        compares=compares,
    )
    assert calls1 == []

    # Tick 2: advancing cleanly to head bbb clears the recorded stale marker and updates bbb.
    calls2, _ = _run(
        tmp_path,
        [_pr(9, head="bbb", state="BEHIND", labels=(LABEL, RETRIED), checks=[_check("smoke", "FAILURE", run=88)])],
        timelines={9: tl},
        compares=compares,
    )
    assert calls2 == [f"pr edit 9 -R o/r --remove-label {RETRIED}", "api -X PUT repos/o/r/pulls/9/update-branch -f expected_head_sha=bbb"]


def test_a_failed_update_is_retried_next_tick(tmp_path: Path) -> None:
    calls, out = _run(tmp_path, [_pr(1, state="BEHIND"), _pr(2, state="BLOCKED")],
                      timelines={1: _timeline(12), 2: _timeline(8)}, fail=("update-branch",))
    assert calls == ["api -X PUT repos/o/r/pulls/1/update-branch -f expected_head_sha=sha1"]
    assert "retried next tick" in out


def test_update_then_revalidate_then_arm(tmp_path: Path) -> None:
    tl = _timeline(10, 20)
    # Tick 1: behind, so it is updated, not armed.
    calls, _ = _run(tmp_path, [_pr(1, head="aaa", state="BEHIND")], timelines={1: tl},
                    compares={"aaa": CHANGE_A})
    assert calls == ["api -X PUT repos/o/r/pulls/1/update-branch -f expected_head_sha=aaa"]
    # Tick 2: the update moved the head; review is being re-evaluated. Hold.
    calls, out = _run(tmp_path, [_pr(1, head="bbb", review=None)], timelines={1: tl},
                      compares={"aaa": CHANGE_A, "bbb": CHANGE_A_REBASED})
    assert calls == []
    assert "review=MISSING" in out
    # Tick 3: the new head's content matches the approval and review passed.
    calls, _ = _run(tmp_path, [_pr(1, head="bbb")], timelines={1: tl},
                    compares={"aaa": CHANGE_A, "bbb": CHANGE_A_REBASED})
    assert calls == [_arm(1, "bbb")]


def test_a_script_armed_holder_left_behind_is_disarmed_before_updating(tmp_path: Path) -> None:
    calls, out = _run(tmp_path, [_pr(3, armed_min_ago=30, state="BEHIND")], base_idle_min=20, arms={3: 30})
    assert calls == ["pr merge 3 -R o/r --disable-auto", "api -X PUT repos/o/r/pulls/3/update-branch -f expected_head_sha=sha3"]
    assert "disarming to update" in out


# --- notices on the PR -------------------------------------------------------------


def _notices(calls: list[str]) -> list[str]:
    return [c for c in calls if c.startswith("pr comment")]


def test_a_conflicting_queued_pr_gets_one_notice(tmp_path: Path) -> None:
    calls, _ = _run(tmp_path, [_pr(1, mergeable="CONFLICTING", head="aaa")], PR_QUEUE_NOTIFY="1")
    notices = _notices(calls)
    assert len(notices) == 1
    assert "<!-- pr-queue-notice conflicting aaa -->" in notices[0]
    assert "remove the `approved-to-merge` label, then add it" in notices[0]


def test_a_notice_already_on_the_pr_is_not_repeated(tmp_path: Path) -> None:
    d = tmp_path / "gh"
    d.mkdir(parents=True)
    (d / "comments_1.txt").write_text("<!-- pr-queue-notice conflicting aaa -->\n**Merge queue:** skipped\n")
    calls, _ = _run(tmp_path, [_pr(1, mergeable="CONFLICTING", head="aaa")], PR_QUEUE_NOTIFY="1")
    assert _notices(calls) == []


def test_a_new_head_gets_a_fresh_notice(tmp_path: Path) -> None:
    d = tmp_path / "gh"
    d.mkdir(parents=True)
    (d / "comments_1.txt").write_text("<!-- pr-queue-notice conflicting aaa -->\n")
    calls, _ = _run(tmp_path, [_pr(1, mergeable="CONFLICTING", head="bbb")], PR_QUEUE_NOTIFY="1")
    assert len(_notices(calls)) == 1


def test_an_unreviewed_pr_is_told_to_run_the_review(tmp_path: Path) -> None:
    state = "NEUTRAL"
    pr = _pr(1, review=None, checks=[_check("test"), _check("review", state, run=5)])
    calls, _ = _run(tmp_path, [pr], PR_QUEUE_NOTIFY="1")
    notices = _notices(calls)
    assert notices and "review.sh" in notices[0] and f"review={state}" in notices[0]


def test_retries_exhausted_names_the_failing_checks(tmp_path: Path) -> None:
    pr = _pr(9, labels=(LABEL, RETRIED), checks=[_check("smoke", "FAILURE")])
    calls, _ = _run(tmp_path, [pr], PR_QUEUE_NOTIFY="1")
    notices = _notices(calls)
    assert notices and "smoke still failing" in notices[0] and "merge-retried" in notices[0]


def test_a_changed_approval_is_told_to_renew(tmp_path: Path) -> None:
    tl = _timeline(10, 20)  # one timeline for both ticks: the pin is keyed on the label time
    # Tick 1: #3 holds the slot, so #1 is only pinned at aaa.
    _run(tmp_path, [_pr(3, labels=(), armed_min_ago=5), _pr(1, head="aaa")],
         timelines={1: tl}, compares={"aaa": CHANGE_A})
    # Tick 2: #1's content changed.
    calls, _ = _run(tmp_path, [_pr(1, head="ccc")], timelines={1: tl},
                    compares={"aaa": CHANGE_A, "ccc": CHANGE_B}, PR_QUEUE_NOTIFY="1")
    notices = _notices(calls)
    assert notices and "remove the `approved-to-merge` label, then add it" in notices[0]


def test_transient_waits_post_no_notice(tmp_path: Path) -> None:
    calls, _ = _run(tmp_path, [_pr(1, review=None)], PR_QUEUE_NOTIFY="1")
    assert _notices(calls) == []


def test_an_unreadable_comment_list_posts_nothing(tmp_path: Path) -> None:
    # Without the existing comments the dedupe cannot work: post nothing
    # rather than risk a notice on every tick.
    d = tmp_path / "gh"
    d.mkdir(parents=True)
    (d / "comments_1.fail").write_text("")
    calls, _ = _run(tmp_path, [_pr(1, mergeable="CONFLICTING")], PR_QUEUE_NOTIFY="1")
    assert _notices(calls) == []


# --- operator-only PRs --------------------------------------------------------------


def test_a_governance_sensitive_pr_is_never_armed(tmp_path: Path) -> None:
    calls, out = _run(tmp_path, [_pr(1, labels=(LABEL, "governance-sensitive")), _pr(2)],
                      timelines={1: _timeline(12), 2: _timeline(8)}, PR_QUEUE_NOTIFY="1")
    assert _arm(1) not in calls and calls[-1] == _arm(2)
    notices = _notices(calls)
    assert len(notices) == 1 and AGENT_LANDS in notices[0]


def test_a_script_armed_pr_that_becomes_governance_sensitive_is_disarmed(tmp_path: Path) -> None:
    pr = _pr(3, labels=(LABEL, "governance-sensitive"), armed_min_ago=20)
    calls, out = _run(tmp_path, [pr, _pr(4)], arms={3: 20})
    assert calls == ["pr merge 3 -R o/r --disable-auto", _arm(4)]
    assert AGENT_LANDS in out


def test_operator_only_labels_are_configurable(tmp_path: Path) -> None:
    calls, _ = _run(tmp_path, [_pr(1, labels=(LABEL, "governance-sensitive"))], PR_QUEUE_OPERATOR_ONLY_LABELS="")
    assert calls == [_arm(1)]


# --- sensitivity, checked by the queue itself ------------------------------------------


def _manifest(tmp_path: Path, *rows: str) -> None:
    (tmp_path / "manifest.tsv").write_text("# header\n" + "".join(r + "\n" for r in rows))


def test_a_whole_file_sensitive_entry_is_never_armed_even_unlabelled(tmp_path: Path) -> None:
    # CI's label is best-effort (a fork's token cannot apply it); the queue checks itself.
    _manifest(tmp_path, "f\t-\tanti-gaming test")
    calls, out = _run(tmp_path, [_pr(1, head="aaa"), _pr(2, head="bbb")],
                      timelines={1: _timeline(12), 2: _timeline(8)},
                      compares={"aaa": CHANGE_A, "bbb": _files(("g", "modified", "b1", "+x"))})
    assert calls == [_arm(2, "bbb")]
    assert "#1 touches a governance-sensitive surface (f)" in out


def test_a_symbol_entry_matches_only_changed_lines(tmp_path: Path) -> None:
    hit = _files(("f", "modified", "b1", "@@ -1 +1 @@\n-RISK_APPROVE_THRESHOLD = 0.3\n+RISK_APPROVE_THRESHOLD = 0.9"))
    # The symbol only in an unchanged context line does not count, as in CI.
    miss = _files(("f", "modified", "b2", "@@ -9 +9 @@\n ctx RISK_APPROVE_THRESHOLD\n-a\n+b"))
    for sub, compare, expected in (("hit", hit, []), ("miss", miss, [_arm(1, "aaa")])):
        d = tmp_path / sub
        d.mkdir()
        _manifest(d, "f\tRISK_APPROVE_THRESHOLD\trisk line")
        calls, _ = _run(d, [_pr(1, head="aaa")], compares={"aaa": compare})
        assert calls == expected, sub


def test_python_function_body_edit_is_caught_by_queue_ast_check(tmp_path: Path) -> None:
    """Parity with check_governance_sensitivity.sh --diff: body edits inside a listed Python function are sensitive even without the symbol name on changed lines or a label."""
    old_py = (
        "ADMISSION_WEIGHT_FLOOR = 0.65\n"
        "\n"
        "def calibration_admission_refusals(weight: float, conf: float | None) -> list[str]:\n"
        "    reasons: list[str] = []\n"
        "    if conf is None:\n"
        "        reasons.append('no_confidence')\n"
        "    if weight < ADMISSION_WEIGHT_FLOOR:\n"
        "        reasons.append('below_floor')\n"
        "    return reasons\n"
        "\n"
        "def unrelated_helper() -> int:\n"
        "    return 1\n"
    )
    hit_py = old_py.replace("    if conf is None:\n        reasons.append('no_confidence')\n", "")
    miss_py = old_py.replace("    return 1\n", "    return 2\n")
    bad_syntax_py = old_py + "\ndef broken(:\n"

    # 1. Deleting a refusal condition inside calibration_admission_refusals (no symbol name on changed lines)
    #    must be caught as sensitive — never armed under delegation=0 and never promoted as ready-when-validated.
    d_hit = tmp_path / "hit"
    d_hit.mkdir()
    _manifest(d_hit, "src/calibration_delivery.py\tADMISSION_WEIGHT_FLOOR|calibration_admission_refusals\trefusal gate")
    gh_hit = d_hit / "gh"
    gh_hit.mkdir(parents=True)
    (gh_hit / "contents_master_src__calibration_delivery.py").write_text(old_py)
    (gh_hit / "contents_aaa_src__calibration_delivery.py").write_text(hit_py)
    hit_patch = (
        "@@ -3,7 +3,5 @@ def calibration_admission_refusals(weight: float, conf: float | None) -> list[st\n"
        " def calibration_admission_refusals(weight: float, conf: float | None) -> list[str]:\n"
        "     reasons: list[str] = []\n"
        "-    if conf is None:\n"
        "-        reasons.append('no_confidence')\n"
        "     if weight < ADMISSION_WEIGHT_FLOOR:\n"
        "         reasons.append('below_floor')\n"
        "     return reasons\n"
    )
    calls, out = _run(
        d_hit,
        [_pr(1, head="aaa")],
        compares={"aaa": _files(("src/calibration_delivery.py", "modified", "b1", hit_patch))},
    )
    assert calls == []
    assert "governance-sensitive surface (src/calibration_delivery.py)" in out

    # Also verify a ready-when-validated draft with that same body edit is NOT promoted
    # even when delegation is enabled and review_policy covers the path.
    d_decl = tmp_path / "declared_hit"
    d_decl.mkdir()
    _manifest(d_decl, "src/calibration_delivery.py\tADMISSION_WEIGHT_FLOOR|calibration_admission_refusals\trefusal gate")
    _review_policy(d_decl, "src/calibration_delivery.py")
    gh_decl = d_decl / "gh"
    gh_decl.mkdir(parents=True)
    (gh_decl / "contents_master_src__calibration_delivery.py").write_text(old_py)
    (gh_decl / "contents_aaa_src__calibration_delivery.py").write_text(hit_py)
    calls_decl, out_decl = _run(
        d_decl,
        [_declared(head="aaa", body="Classification: fix\n")],
        timelines={1: _declaration(declared_min_ago=DAY + 60, pushed_min_ago=DAY + 90)},
        compares={"aaa": _files(("src/calibration_delivery.py", "modified", "b1", hit_patch))},
        PR_QUEUE_SENSITIVE_DELEGATED="1",
    )
    assert calls_decl == []
    assert "declared ready but touches a governance-sensitive surface" in out_decl

    # 2. Editing an unrelated helper outside listed symbol spans in the same .py file is NOT sensitive.
    d_miss = tmp_path / "miss"
    d_miss.mkdir()
    _manifest(d_miss, "src/calibration_delivery.py\tADMISSION_WEIGHT_FLOOR|calibration_admission_refusals\trefusal gate")
    gh_miss = d_miss / "gh"
    gh_miss.mkdir(parents=True)
    (gh_miss / "contents_master_src__calibration_delivery.py").write_text(old_py)
    (gh_miss / "contents_aaa_src__calibration_delivery.py").write_text(miss_py)
    miss_patch = (
        "@@ -10,3 +10,3 @@\n"
        " \n"
        " def unrelated_helper() -> int:\n"
        "-    return 1\n"
        "+    return 2\n"
    )
    calls_miss, _ = _run(
        d_miss,
        [_pr(1, head="aaa")],
        compares={"aaa": _files(("src/calibration_delivery.py", "modified", "b2", miss_patch))},
    )
    assert calls_miss == [_arm(1, "aaa")]

    # 3. Unreadable file snapshot from GitHub contents API fails closed (not armed, no false sensitive notice).
    d_unreadable = tmp_path / "unreadable"
    d_unreadable.mkdir()
    _manifest(d_unreadable, "src/calibration_delivery.py\tADMISSION_WEIGHT_FLOOR|calibration_admission_refusals\trefusal gate")
    calls_unr, out_unr = _run(
        d_unreadable,
        [_pr(1, head="aaa")],
        compares={"aaa": _files(("src/calibration_delivery.py", "modified", "b3", miss_patch))},
    )
    assert calls_unr == []
    assert "file contents could not be read for AST check" in out_unr

    # 4. SyntaxError in touched manifest .py file fails closed as sensitive.
    d_syntax = tmp_path / "syntax"
    d_syntax.mkdir()
    _manifest(d_syntax, "src/calibration_delivery.py\tADMISSION_WEIGHT_FLOOR|calibration_admission_refusals\trefusal gate")
    gh_syn = d_syntax / "gh"
    gh_syn.mkdir(parents=True)
    (gh_syn / "contents_master_src__calibration_delivery.py").write_text(old_py)
    (gh_syn / "contents_aaa_src__calibration_delivery.py").write_text(bad_syntax_py)
    syn_patch = "@@ -12,0 +13,2 @@\n+\n+def broken(:\n"
    calls_syn, out_syn = _run(
        d_syntax,
        [_pr(1, head="aaa")],
        compares={"aaa": _files(("src/calibration_delivery.py", "modified", "b4", syn_patch))},
    )
    assert calls_syn == []
    assert "governance-sensitive surface (src/calibration_delivery.py)" in out_syn


def test_a_sensitive_file_with_no_patch_fails_closed(tmp_path: Path) -> None:
    _manifest(tmp_path, "f\tSOME_CONSTANT\twhy")
    calls, out = _run(tmp_path, [_pr(1, head="aaa")], compares={"aaa": _files(("f", "modified", "b1", None))})
    assert calls == []
    assert "no patch to check" in out


def test_a_missing_manifest_fails_closed(tmp_path: Path) -> None:
    calls, out = _run(tmp_path, [_pr(1)], PR_QUEUE_SENSITIVITY_MANIFEST=str(tmp_path / "gone.tsv"))
    assert calls == []
    assert "manifest could not be read" in out


def test_a_fork_pr_is_never_armed(tmp_path: Path) -> None:
    calls, out = _run(tmp_path, [_pr(1, fork=True), _pr(2)], timelines={1: _timeline(12), 2: _timeline(8)})
    assert calls == [_arm(2)]
    assert "#1 is labelled a fork" in out or "a fork" in out



def test_a_script_armed_pr_is_disarmed_the_moment_it_is_seen_behind(tmp_path: Path) -> None:
    # No grace: GitHub's updater can move the head within a minute, and the
    # arm must not outlive the head it validated.
    calls, _ = _run(tmp_path, [_pr(3, armed_min_ago=30, state="BEHIND")], base_idle_min=0, arms={3: 30})
    assert calls == [
        "pr merge 3 -R o/r --disable-auto",
        "api -X PUT repos/o/r/pulls/3/update-branch -f expected_head_sha=sha3",
    ]


def test_an_operator_armed_pr_just_behind_is_left_inside_the_grace(tmp_path: Path) -> None:
    calls, _ = _run(tmp_path, [_pr(3, labels=("operator-armed",), armed_min_ago=30, state="BEHIND")], base_idle_min=0)
    assert calls == []


# --- the queue owns arming ------------------------------------------------------


def test_a_hand_arm_is_disarmed_with_a_notice(tmp_path: Path) -> None:
    calls, out = _run(tmp_path, [_pr(3, labels=(), armed_min_ago=5, head="ccc")], PR_QUEUE_NOTIFY="1")
    assert calls[0] == "pr merge 3 -R o/r --disable-auto"
    notices = _notices(calls)
    assert len(notices) == 1 and "armed by hand" in notices[0] and "operator-armed" in notices[0]
    assert "#3 armed but it was armed outside the queue" in out


def test_an_operator_armed_pr_is_left_alone_and_holds_the_slot(tmp_path: Path) -> None:
    calls, _ = _run(tmp_path, [_pr(3, labels=("operator-armed",), armed_min_ago=5), _pr(4)])
    assert calls == []


def test_seven_hand_arms_are_all_cleared_and_the_queue_moves(tmp_path: Path) -> None:
    # 2026-09-27: seven hand-armed PRs, none mergeable, stalled the queue for hours.
    armed = [_pr(n, armed_min_ago=30, checks=[_check("smoke", "FAILURE")]) for n in range(10, 17)]
    calls, _ = _run(tmp_path, armed + [_pr(20)], timelines={20: _timeline(8)})
    assert [c for c in calls if "--disable-auto" in c] == [f"pr merge {n} -R o/r --disable-auto" for n in range(10, 17)]
    assert calls[-1] == _arm(20)



def test_a_sensitive_pr_with_a_pending_review_does_not_hold_the_order(tmp_path: Path) -> None:
    # It will never be armed, so waiting on its review would stall the queue.
    _manifest(tmp_path, "f\t-\tanti-gaming test")
    pending = _pr(1, head="aaa", review=None, checks=[_check("review", "", status="IN_PROGRESS")])
    calls, _ = _run(tmp_path, [pending, _pr(2, head="bbb")], timelines={1: _timeline(12), 2: _timeline(8)},
                    compares={"aaa": CHANGE_A, "bbb": _files(("g", "modified", "b1", "+x"))})
    assert calls == [_arm(2, "bbb")]


def test_an_operator_armed_pr_is_left_alone_even_right_after_a_queue_arm(tmp_path: Path) -> None:
    # The queue's arm record would match within its tolerance; the label wins.
    pr = _pr(3, labels=(LABEL, "operator-armed"), armed_min_ago=0.5, review=None,
             checks=[_check("review", "NEUTRAL")])
    calls, _ = _run(tmp_path, [pr], arms={3: 0.5})
    assert calls == []


def test_an_operator_rearm_that_is_behind_is_not_taken_for_the_queues_own(tmp_path: Path) -> None:
    # Review on #2561: the BEHIND holder path re-ran arm attribution and would
    # disarm an operator re-arm made within the tolerance of the queue's record.
    pr = _pr(3, labels=(LABEL, "operator-armed"), armed_min_ago=0.5, state="BEHIND")
    calls, _ = _run(tmp_path, [pr], base_idle_min=0, arms={3: 0.5})
    assert "pr merge 3 -R o/r --disable-auto" not in calls


def test_the_queue_never_arms_an_operator_armed_pr(tmp_path: Path) -> None:
    # A leftover operator-armed label would otherwise shield the queue's own arm.
    # The operator-armed label went on long ago and was never armed: a leftover.
    old_label = _timeline(12) + [{"event": "labeled", "label": {"name": "operator-armed"}, "created_at": _iso(60)}]
    calls, out = _run(tmp_path, [_pr(1, labels=(LABEL, "operator-armed")), _pr(2)],
                      timelines={1: old_label, 2: _timeline(8)})
    assert calls == [_arm(2)]


def test_a_queue_arm_that_turns_out_sensitive_is_disarmed(tmp_path: Path) -> None:
    _manifest(tmp_path, "f\t-\tanti-gaming test")
    calls, out = _run(tmp_path, [_pr(3, head="aaa", armed_min_ago=20)], arms={3: 20},
                      compares={"aaa": CHANGE_A})
    assert calls == ["pr merge 3 -R o/r --disable-auto"]
    assert "governance-sensitive surface (f)" in out


def test_an_operator_arm_takes_the_slot_from_a_queue_arm(tmp_path: Path) -> None:
    # Two arms at once would let GitHub update and merge the queue's without
    # re-running review; the queue's yields and keeps its label.
    queue_armed = _pr(3, armed_min_ago=20)
    operator = _pr(4, labels=("operator-armed",), armed_min_ago=2)
    calls, out = _run(tmp_path, [queue_armed, operator], arms={3: 20})
    assert calls == ["pr merge 3 -R o/r --disable-auto"]
    assert "the operator armed #4, which takes the slot" in out


def test_by_default_the_manifest_is_read_from_the_base_branch(tmp_path: Path) -> None:
    # The deploy checkout can lag master; CI judges against master's manifest.
    d = tmp_path / "gh"
    d.mkdir(parents=True)
    (d / "manifest_remote.tsv").write_text("# rules\nf\t-\tanti-gaming test\n")
    calls, out = _run(tmp_path, [_pr(1, head="aaa")], compares={"aaa": CHANGE_A},
                      PR_QUEUE_SENSITIVITY_MANIFEST_UNSET="1")
    assert calls == []
    assert "governance-sensitive surface (f)" in out


def test_an_unreadable_remote_manifest_fails_closed(tmp_path: Path) -> None:
    calls, out = _run(tmp_path, [_pr(1)], PR_QUEUE_SENSITIVITY_MANIFEST_UNSET="1")
    assert calls == []
    assert "manifest could not be read" in out


def test_unreadable_manifest_or_diff_posts_no_false_sensitive_notices_and_preserves_order(tmp_path: Path) -> None:
    # Regression for cirwel/unitares#3385, #3384, #3409: a transient failure to
    # read the base manifest or a PR compare must still fail closed (neither
    # promoting declared drafts nor arming queued PRs), without posting
    # permanent comments claiming those diffs touch a governance-sensitive
    # surface, and without letting #3 jump ahead of #2 in FIFO order.
    declared = _declared(10, head="ddd")
    calls, out = _run(
        tmp_path,
        [declared, _pr(1, head="aaa"), _pr(2, head="bbb")],
        timelines={10: _declaration(), 1: _timeline(12), 2: _timeline(8)},
        PR_QUEUE_SENSITIVITY_MANIFEST_UNSET="1",
        PR_QUEUE_NOTIFY="1",
    )
    assert calls == []
    assert _notices(calls) == []
    assert "#10 declared ready, but the sensitivity manifest could not be read" in out
    assert "#1 queued, but the sensitivity manifest could not be read" in out
    assert "touches a governance-sensitive surface" not in out

    # Likewise when #1 is already pinned in the queue and its compare transiently
    # fails on a later tick: neither #1 nor #2 is armed on ticks 1..2, and no
    # false sensitive notice is posted; at PR_QUEUE_UNREADABLE_TICKS (3), #1
    # gets an accurate unreadable-diff hand-merge notice and #2 arms behind it;
    # and if #1's compare recovers on a later tick, #1 clears its streak and arms.
    d2 = tmp_path / "cmp_fail"
    d2.mkdir()
    t1 = _timeline(12)
    t2 = _timeline(8)
    (d2 / "state").mkdir()
    (d2 / "state" / "approvals").write_text(
        f"1 aaa {t1[-1]['created_at']} fp1\n2 bbb {t2[-1]['created_at']} fp2\n"
    )
    for tick in (1, 2):
        calls2, out2 = _run(
            d2,
            [_pr(1, head="aaa"), _pr(2, head="bbb")],
            timelines={1: t1, 2: t2},
            compares={"aaa": None, "bbb": PLAIN},
            PR_QUEUE_NOTIFY="1",
        )
        assert calls2 == []
        assert _notices(calls2) == []
        assert f"#1 queued, but its diff could not be checked ({tick} of 3 on aaa); nothing armed this tick" in out2

    calls3, out3 = _run(
        d2,
        [_pr(1, head="aaa"), _pr(2, head="bbb")],
        timelines={1: t1, 2: t2},
        compares={"aaa": None, "bbb": PLAIN},
        PR_QUEUE_NOTIFY="1",
    )
    notices3 = _notices(calls3)
    assert len(notices3) == 1
    assert "sensitive-unreadable aaa" in notices3[0]
    assert "touches a governance-sensitive surface" not in notices3[0]
    assert _arm(2, "bbb") in calls3
    assert "#1 queued, but its diff could not be checked (3 times on aaa)" in out3

    # Once #2 has merged and #1's compare recovers, #1 arms on its own.
    calls4, _ = _run(
        d2,
        [_pr(1, head="aaa")],
        timelines={1: t1},
        compares={"aaa": PLAIN},
        PR_QUEUE_NOTIFY="1",
    )
    assert calls4 == [_arm(1, "aaa")]


def test_an_armed_pr_whose_compare_fails_disarms_and_keeps_its_slot(tmp_path: Path) -> None:
    t1 = _timeline(10)
    t2 = _timeline(8)
    calls, out = _run(
        tmp_path,
        [_pr(1, head="aaa", armed_min_ago=5), _pr(2, head="bbb")],
        arms={1: 5},
        timelines={1: t1, 2: t2},
        compares={"aaa": None, "bbb": PLAIN},
        PR_QUEUE_NOTIFY="1",
    )
    assert calls == ["pr merge 1 -R o/r --disable-auto"]
    assert "a disarmed PR's sensitivity check could not run; nothing else armed this tick" in out

    # Seed #1's existing approval pin (written when #1 originally entered the queue).
    (tmp_path / "state" / "approvals").write_text(
        f"1 aaa {t1[-1]['created_at']} fp1\n2 bbb {t2[-1]['created_at']} fp2\n"
    )
    # Tick 2: #1 is now queued at count 2 of 3 and still holds.
    calls2, out2 = _run(
        tmp_path,
        [_pr(1, head="aaa"), _pr(2, head="bbb")],
        timelines={1: t1, 2: t2},
        compares={"aaa": None, "bbb": PLAIN},
        PR_QUEUE_NOTIFY="1",
    )
    assert calls2 == []
    assert "#1 queued, but its diff could not be checked (2 of 3 on aaa); nothing armed this tick" in out2

    # Tick 3 (the 3rd consecutive failing tick): notice posts on #1 and #2 arms.
    calls3, _ = _run(
        tmp_path,
        [_pr(1, head="aaa"), _pr(2, head="bbb")],
        timelines={1: t1, 2: t2},
        compares={"aaa": None, "bbb": PLAIN},
        PR_QUEUE_NOTIFY="1",
    )
    assert len(_notices(calls3)) == 1
    assert "sensitive-unreadable aaa" in _notices(calls3)[0]
    assert _arm(2, "bbb") in calls3


def test_persistently_unreadable_manifest_fails_tick_without_spamming_prs(tmp_path: Path) -> None:
    declared = _declared(10, head="ddd")
    for tick in (1, 2):
        calls, out = _run(
            tmp_path,
            [declared, _pr(1, head="aaa")],
            timelines={10: _declaration(), 1: _timeline(12)},
            PR_QUEUE_SENSITIVITY_MANIFEST_UNSET="1",
            PR_QUEUE_NOTIFY="1",
        )
        assert calls == []
        assert _notices(calls) == []

    # Third consecutive unreadable-manifest tick exits non-zero (rc=1) for
    # automation alerting, still without commenting on individual PRs.
    d = tmp_path / "gh"
    (d / "calls.log").write_text("")
    res = subprocess.run(
        ["bash", str(SCRIPT)],
        env={
            **{k: v for k, v in os.environ.items() if k != "PR_QUEUE_SENSITIVITY_MANIFEST"},
            "PATH": f"{d}{os.pathsep}{os.environ['PATH']}",
            "FAKE_GH_DIR": str(d),
            "PR_BABYSITTER_REPO": "o/r",
            "PR_QUEUE_BASE": "master",
            "PR_QUEUE_STATE_FILE": str(tmp_path / "state" / "approvals"),
            "PR_QUEUE_NOTIFY": "1",
            "PR_QUEUE_READ_RETRY_DELAY": "0",
            "PR_QUEUE_REVIEW_POLICY": str(_review_policy(tmp_path)),
        },
        text=True,
        capture_output=True,
        check=False,
    )
    assert res.returncode == 1
    assert "across 3 consecutive ticks; failing tick" in res.stdout
    assert (d / "calls.log").read_text().strip() == ""


def test_manifest_read_recovers_on_single_transient_api_blip(tmp_path: Path) -> None:
    d = tmp_path / "gh"
    d.mkdir(parents=True)
    # Emit HTTP error JSON to stdout on the first /commits/ and /contents/ reads
    # so gh_read_once_retry must discard failed stdout instead of concatenating it.
    orig_fake_gh = FAKE_GH.replace(
        '    */commits/*)\n',
        '    */commits/*)\n'
        '      if [ ! -f "$d/base_tried_once" ]; then\n'
        '        : > "$d/base_tried_once"\n'
        '        echo \'{"message":"Bad Gateway"}\'\n'
        '        exit 1\n'
        '      fi\n',
    ).replace(
        '      [ -f "$d/manifest_remote.tsv" ] || exit 1\n',
        '      if [ ! -f "$d/manifest_tried_once" ]; then\n'
        '        : > "$d/manifest_tried_once"\n'
        '        echo \'{"message":"Service Unavailable"}\'\n'
        '        exit 1\n'
        '      fi\n'
        '      [ -f "$d/manifest_remote.tsv" ] || exit 1\n',
    )
    (d / "manifest_remote.tsv").write_text("# rules\nf\t-\tanti-gaming test\n")
    _run(
        tmp_path,
        [_pr(1, head="aaa")],
        compares={"aaa": PLAIN},
        PR_QUEUE_SENSITIVITY_MANIFEST_UNSET="1",
    )
    # _run writes FAKE_GH fresh; patch gh script and re-invoke once to verify retry
    # neither concatenates error JSON onto base_sha nor corrupts decoded manifest_rows.
    (d / "gh").write_text(orig_fake_gh)
    (d / "gh").chmod(0o755)
    (d / "calls.log").write_text("")
    state_file = tmp_path / "state_retry" / "approvals"
    res = subprocess.run(
        ["bash", str(SCRIPT)],
        env={
            **{k: v for k, v in os.environ.items() if k != "PR_QUEUE_SENSITIVITY_MANIFEST"},
            "PATH": f"{d}{os.pathsep}{os.environ['PATH']}",
            "FAKE_GH_DIR": str(d),
            "PR_BABYSITTER_REPO": "o/r",
            "PR_QUEUE_BASE": "master",
            "PR_QUEUE_STATE_FILE": str(state_file),
            "PR_QUEUE_NOTIFY": "1",
            "PR_QUEUE_READ_RETRY_DELAY": "0",
            "PR_QUEUE_REVIEW_POLICY": str(_review_policy(tmp_path)),
        },
        text=True,
        capture_output=True,
        check=False,
    )
    assert res.returncode == 0, res.stdout + res.stderr
    retry_calls = [line for line in (d / "calls.log").read_text().splitlines() if line]
    assert retry_calls == [_arm(1, "aaa")]

    # Also verify a sensitive diff on `f` is still caught after retry (not decoded as garbage).
    (d / "base_tried_once").unlink()
    (d / "manifest_tried_once").unlink()
    (d / "prs.json").write_text(json.dumps([_pr(2, head="ccc")]))
    (d / "timeline_2.json").write_text(json.dumps(_timeline(10)))
    (d / "compare_ccc.json").write_text(json.dumps(CHANGE_A))
    (d / "calls.log").write_text("")
    res_sens = subprocess.run(
        ["bash", str(SCRIPT)],
        env={
            **{k: v for k, v in os.environ.items() if k != "PR_QUEUE_SENSITIVITY_MANIFEST"},
            "PATH": f"{d}{os.pathsep}{os.environ['PATH']}",
            "FAKE_GH_DIR": str(d),
            "PR_BABYSITTER_REPO": "o/r",
            "PR_QUEUE_BASE": "master",
            "PR_QUEUE_STATE_FILE": str(tmp_path / "state_retry_sens" / "approvals"),
            "PR_QUEUE_NOTIFY": "0",
            "PR_QUEUE_READ_RETRY_DELAY": "0",
            "PR_QUEUE_REVIEW_POLICY": str(_review_policy(tmp_path)),
        },
        text=True,
        capture_output=True,
        check=False,
    )
    assert res_sens.returncode == 0, res_sens.stdout + res_sens.stderr
    assert (d / "calls.log").read_text().strip() == ""
    assert "governance-sensitive surface (f)" in res_sens.stdout


def test_a_fresh_operator_armed_label_reserves_the_slot(tmp_path: Path) -> None:
    # ship.sh --auto-merge labels, then arms, in two calls; a tick in between
    # must not arm another PR alongside the operator's.
    fresh = [{"event": "labeled", "label": {"name": "operator-armed"}, "created_at": _iso(2)}]
    calls, out = _run(tmp_path, [_pr(1, labels=("operator-armed",)), _pr(2)],
                      timelines={1: fresh, 2: _timeline(8)})
    assert calls == []
    assert "holding the slot for the operator" in out


def test_an_arm_that_appears_mid_tick_stops_the_queue_arming(tmp_path: Path) -> None:
    # The operator (or ship.sh) armed #9 after this tick took its snapshot.
    d = tmp_path / "gh"
    d.mkdir(parents=True)
    (d / "prs_live.json").write_text(json.dumps([_pr(9, labels=("operator-armed",), armed_min_ago=0.1)]))
    calls, out = _run(tmp_path, [_pr(1)])
    assert calls == []
    assert "#9 was armed since this tick began" in out


def test_master_moving_mid_tick_arms_nothing(tmp_path: Path) -> None:
    # The PR data describes the base as it stood when the tick began.
    d = tmp_path / "gh"
    d.mkdir(parents=True)
    (d / "base_moved").write_text("newbase\n")
    calls, out = _run(tmp_path, [_pr(1)])
    assert calls == []
    assert "master moved during this tick" in out



@pytest.mark.parametrize("stuck", ["unknown", "pending-review"])
def test_a_sensitive_pr_never_holds_the_order(tmp_path: Path, stuck: str) -> None:
    # It will never be armed, so neither an UNKNOWN mergeability nor a pending
    # review on it may stall the PRs behind it.
    _manifest(tmp_path, "f\t-\tanti-gaming test")
    if stuck == "unknown":
        first = _pr(1, head="aaa", mergeable="UNKNOWN")
    else:
        first = _pr(1, head="aaa", review=None, checks=[_check("review", "", status="IN_PROGRESS")])
    calls, _ = _run(tmp_path, [first, _pr(2, head="bbb")], timelines={1: _timeline(12), 2: _timeline(8)},
                    compares={"aaa": CHANGE_A, "bbb": _files(("g", "modified", "b1", "+x"))})
    assert calls == [_arm(2, "bbb")]


# --- review is required on an auth path, even when advisory elsewhere ------------------


AUTH = _files(("src/identity/deep/tokens.py", "modified", "b1", "@@ -1 +1 @@\n-a\n+b"))
PLAIN = _files(("docs/x.md", "modified", "b2", "@@ -1 +1 @@\n-a\n+b"))


def _unreviewed(n: int, head: str) -> dict:
    return _pr(n, head=head, review=None, checks=[_check("test"), _check("review", "NEUTRAL", run=5)])


def test_an_unreviewed_auth_path_pr_is_skipped_by_default(tmp_path: Path) -> None:
    # `*` matches `/`, as fnmatch does in review_gate.py.
    _review_policy(tmp_path, "src/identity/*")
    calls, out = _run(tmp_path, [_unreviewed(1, "aaa"), _unreviewed(2, "bbb")],
                      timelines={1: _timeline(12), 2: _timeline(8)},
                      compares={"aaa": AUTH, "bbb": PLAIN}, PR_QUEUE_REQUIRED_CHECKS="")
    assert calls == ["pr edit 1 -R o/r --add-label review-requested", _arm(2, "bbb")]
    assert "review=NEUTRAL (required on an auth path: src/identity/deep/tokens.py)" in out


def test_a_reviewed_auth_path_pr_is_armed(tmp_path: Path) -> None:
    _review_policy(tmp_path, "src/identity/*")
    calls, _ = _run(tmp_path, [_pr(1, head="aaa")], compares={"aaa": AUTH}, PR_QUEUE_REQUIRED_CHECKS="")
    assert calls == [_arm(1, "aaa")]


def test_a_rename_out_of_an_auth_path_still_counts(tmp_path: Path) -> None:
    _review_policy(tmp_path, "src/identity/*")
    moved = {"files": [{"filename": "src/elsewhere.py", "previous_filename": "src/identity/a.py",
                        "status": "renamed", "sha": "b3", "patch": "@@ -1 +1 @@\n-a\n+b"}]}
    calls, _ = _run(tmp_path, [_unreviewed(1, "aaa")], compares={"aaa": moved}, PR_QUEUE_REQUIRED_CHECKS="")
    assert calls == ["pr edit 1 -R o/r --add-label review-requested"]


@pytest.mark.parametrize("broken", ["missing", "not-json", "empty-list"])
def test_an_unreadable_review_policy_fails_closed(tmp_path: Path, broken: str) -> None:
    policy = tmp_path / "broken_policy.json"
    if broken == "not-json":
        policy.write_text("{")
    elif broken == "empty-list":
        policy.write_text('{"second_family_paths": []}')
    calls, out = _run(tmp_path, [_unreviewed(1, "aaa")], compares={"aaa": PLAIN},
                      PR_QUEUE_REQUIRED_CHECKS="", PR_QUEUE_REVIEW_POLICY=str(policy))
    assert calls == []
    assert "the review policy could not be read" in out


def test_an_unreadable_diff_fails_closed(tmp_path: Path) -> None:
    _review_policy(tmp_path, "src/identity/*")
    # Approval pinning reads the same diff first and refuses before the review hold runs;
    # either way nothing is armed.
    calls, out = _run(tmp_path, [_unreviewed(1, "aaa")], compares={"aaa": None}, PR_QUEUE_REQUIRED_CHECKS="")
    assert calls == []
    assert "diff unreadable" in out or "its diff could not be checked" in out


def test_the_auth_hold_can_be_switched_off(tmp_path: Path) -> None:
    calls, _ = _run(tmp_path, [_unreviewed(1, "aaa")], compares={"aaa": AUTH},
                    PR_QUEUE_REQUIRED_CHECKS="", PR_QUEUE_REVIEW_POLICY="")
    assert calls == [_arm(1, "aaa")]


def test_a_script_armed_auth_path_pr_left_unreviewed_is_disarmed(tmp_path: Path) -> None:
    _review_policy(tmp_path, "src/identity/*")
    pr = _unreviewed(3, "aaa")
    pr["autoMergeRequest"] = {"mergeMethod": "SQUASH", "enabledAt": _iso(20)}
    calls, out = _run(tmp_path, [pr], compares={"aaa": AUTH}, arms={3: 20}, PR_QUEUE_REQUIRED_CHECKS="")
    assert calls[0] == "pr merge 3 -R o/r --disable-auto"
    assert "required on an auth path" in out


def test_queue_requires_an_explicit_repository_before_using_github(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh = bin_dir / "gh"
    gh.write_text("#!/bin/sh\nexit 99\n")
    gh.chmod(0o755)
    env = {key: value for key, value in os.environ.items() if key not in ("PR_BABYSITTER_REPO", "PR_QUEUE_BASE")}
    env["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    result = subprocess.run(["bash", str(SCRIPT)], env=env, capture_output=True, text=True)
    assert result.returncode != 0
    assert "Set PR_BABYSITTER_REPO" in result.stderr


# --- #3016: 100-check rollup cap and superseded check runs -----------------------


def test_a_rollup_capped_at_100_checks_is_reread_via_pr_view(tmp_path: Path) -> None:
    # gh pr list returns at most 100 statusCheckRollup entries per PR, so
    # `review` can fall off the end on a retriggered head (#3004 / #3016).
    capped = [_check(f"job-{i}", "SUCCESS", run=100 + i) for i in range(100)]
    full = capped + [_check("review", "SUCCESS", run=900)]
    pr = _pr(1, review=None, checks=capped)
    calls, _ = _run(tmp_path, [pr], rollups={1: full})
    assert calls == [_arm(1)]


def test_a_capped_rollup_whose_pr_view_fails_arms_nothing(tmp_path: Path) -> None:
    capped = [_check(f"job-{i}", "SUCCESS", run=100 + i) for i in range(100)]
    pr = _pr(1, review=None, checks=capped)
    calls, out = _run(tmp_path, [pr], rollups={1: None}, expect_rc=1)
    assert calls == []
    assert "hit 100-entry cap and gh pr view failed" in out


def test_a_superseded_failure_does_not_block_a_passing_rerun(tmp_path: Path) -> None:
    # Earlier attempt on the same head failed `test (3.12)` and posted `review`
    # NEUTRAL; the newer run on the same head passed both.
    checks = [
        _check("test (3.12)", "FAILURE", run=70, started_min_ago=30, completed_min_ago=25),
        _check("test (3.12)", "SUCCESS", run=71, started_min_ago=10, completed_min_ago=5),
        _check("review", "NEUTRAL", run=80, started_min_ago=30, completed_min_ago=29),
        _check("review", "SUCCESS", run=81, started_min_ago=9, completed_min_ago=8),
    ]
    calls, _ = _run(tmp_path, [_pr(1, review=None, checks=checks)])
    assert calls == [_arm(1)]


def test_a_newer_failure_still_blocks_after_an_earlier_success(tmp_path: Path) -> None:
    # Even if listed earlier in the array, a newer run (by startedAt) wins.
    checks = [
        _check("test (3.12)", "FAILURE", run=88, started_min_ago=5, completed_min_ago=2),
        _check("test (3.12)", "SUCCESS", run=77, started_min_ago=30, completed_min_ago=25),
    ]
    calls, out = _run(tmp_path, [_pr(1, checks=checks)])
    assert calls == [f"pr edit 1 -R o/r --add-label {RETRIED}", "run rerun 88 --failed -R o/r"]
    assert "re-ran 1 run(s) once" in out


def test_a_later_skipped_run_does_not_mask_an_earlier_result(tmp_path: Path) -> None:
    # Workflows that also trigger on `labeled` (with a job-level `if:` that
    # skips) add a newer SKIPPED CheckRun for the same job name when the
    # approval label is applied. That SKIPPED entry must neither clear an
    # earlier FAILURE nor overwrite an earlier SUCCESS required check.
    checks = [
        _check("test (3.12)", "FAILURE", run=77, started_min_ago=20, completed_min_ago=15),
        _check("test (3.12)", "SKIPPED", run=78, started_min_ago=5, completed_min_ago=5),
        _check("review", "SUCCESS", run=80, started_min_ago=20, completed_min_ago=19),
        _check("review", "SKIPPED", run=81, started_min_ago=5, completed_min_ago=5),
    ]
    calls, _ = _run(tmp_path, [_pr(1, review=None, checks=checks)])
    assert calls == [f"pr edit 1 -R o/r --add-label {RETRIED}", "run rerun 77 --failed -R o/r"]




# --- a failing base ---------------------------------------------------------------


def _base_run(name: str, conclusion: str | None = "failure", *, status: str = "completed",
              started: str = "2027-01-01T00:40:00Z") -> dict:
    return {"name": name, "status": status, "conclusion": conclusion, "started_at": started,
            "completed_at": started if status == "completed" else None}


RED_BASE = [_base_run("test"), _base_run("smoke", "success"), _base_run("review", "success")]


def test_failures_the_base_shares_spend_no_retry_and_the_queue_moves_on(tmp_path: Path) -> None:
    # 2027-01-01: an expired fixture date turned master red; every PR updated
    # onto it failed the same tests, spent its one re-run and stayed parked.
    obs_file = tmp_path / "obs.jsonl"
    calls, out = _run(
        tmp_path,
        [_pr(9, state="BLOCKED", checks=[_check("test", "FAILURE", run=77)]), _pr(10)],
        timelines={9: _timeline(12), 10: _timeline(8)},
        base_checks=RED_BASE,
        PR_QUEUE_OBSERVATIONS_FILE=str(obs_file),
    )
    assert calls == [_arm(10)]
    assert "master at " in out and "is failing test;" in out
    assert "#9: test also failing on master" in out and "no retry spent" in out
    _, obs = _read_obs(obs_file)
    row = next(o for o in obs if o["pr_number"] == 9)
    assert (row["category"], row["reason_key"]) == ("automation_broken", "base-red")
    assert row.get("adoptable_candidate") is False


def test_a_retry_spent_on_the_bases_failures_is_handed_back(tmp_path: Path) -> None:
    calls, out = _run(
        tmp_path,
        [_pr(9, state="BEHIND", labels=(LABEL, RETRIED), checks=[_check("test", "FAILURE", run=77)])],
        base_checks=RED_BASE,
    )
    # No update onto the red base and no re-run; only the marker comes off.
    assert calls == [f"pr edit 9 -R o/r --remove-label {RETRIED}"]
    assert "handed back" in out


def test_once_the_base_is_green_the_handed_back_pr_is_updated(tmp_path: Path) -> None:
    calls, _ = _run(
        tmp_path,
        [_pr(9, state="BEHIND", checks=[_check("test", "FAILURE", run=77)])],
        base_checks=[_base_run("test", "success")],
    )
    assert calls == ["api -X PUT repos/o/r/pulls/9/update-branch -f expected_head_sha=sha9"]


def test_a_failure_the_base_does_not_share_is_retried_as_before(tmp_path: Path) -> None:
    calls, _ = _run(
        tmp_path,
        [_pr(9, state="BLOCKED", checks=[_check("test", "FAILURE", run=77), _check("smoke", "FAILURE", run=78)])],
        base_checks=RED_BASE,
    )
    assert calls == [f"pr edit 9 -R o/r --add-label {RETRIED}", "run rerun 77 --failed -R o/r", "run rerun 78 --failed -R o/r"]


def test_the_pr_that_fixes_the_base_still_arms(tmp_path: Path) -> None:
    calls, _ = _run(tmp_path, [_pr(9, state="CLEAN")], base_checks=RED_BASE)
    assert calls == [_arm(9)]


def test_only_the_newest_finished_base_run_of_a_name_counts(tmp_path: Path) -> None:
    # The base read asks for every run (filter=all), so these reach the script
    # as GitHub sends them and the script itself picks the run that decides.
    older_failure = _base_run("test", started="2027-01-01T00:10:00Z")
    later = "2027-01-01T00:20:00Z"
    cases = [
        (_base_run("test", "success", started=later), False),
        # A skipped or still-running later run leaves the finished failure standing.
        (_base_run("test", "skipped", started=later), True),
        (_base_run("test", None, status="in_progress", started=later), True),
    ]
    for newer, red in cases:
        (tmp_path / "state").mkdir(exist_ok=True)
        for stale in (tmp_path / "state").glob("approvals.*"):
            stale.unlink()
        calls, out = _run(
            tmp_path,
            [_pr(9, state="BLOCKED", checks=[_check("test", "FAILURE", run=77)])],
            base_checks=[newer, older_failure],
        )
        if red:
            assert calls == [], newer
            assert "#9: test also failing on master" in out, newer
        else:
            assert calls == [f"pr edit 9 -R o/r --add-label {RETRIED}", "run rerun 77 --failed -R o/r"], newer
            assert "also failing on master" not in out, newer


def test_a_retry_is_handed_back_once_per_approval(tmp_path: Path) -> None:
    # A base flaking red on a check the PR really fails must not hand the
    # retry back on every red-green swing (the churn #3468 stopped).
    timelines = {9: _timeline(12)}
    retried = _pr(9, state="BEHIND", labels=(LABEL, RETRIED), checks=[_check("test", "FAILURE", run=77)])
    calls, _ = _run(tmp_path, [retried], timelines=timelines, base_checks=RED_BASE)
    assert calls == [f"pr edit 9 -R o/r --remove-label {RETRIED}"]
    calls, out = _run(tmp_path, [retried], timelines=timelines, base_checks=RED_BASE)
    assert calls == []
    assert "already handed back once for this approval" in out
    # A renewed approval is a new lineage and may be handed back again.
    calls, _ = _run(tmp_path, [retried], timelines={9: _timeline(3)}, base_checks=RED_BASE)
    assert calls == [f"pr edit 9 -R o/r --remove-label {RETRIED}"]


def test_a_failed_hand_back_is_not_counted(tmp_path: Path) -> None:
    timelines = {9: _timeline(12)}
    retried = _pr(9, state="BEHIND", labels=(LABEL, RETRIED), checks=[_check("test", "FAILURE", run=77)])
    calls, out = _run(tmp_path, [retried], timelines=timelines, base_checks=RED_BASE, fail=("--remove-label",),
                      PR_QUEUE_NOTIFY="1")
    assert "could not remove merge-retried" in out
    assert _notices(calls) == []  # neither promise is true yet
    calls, _ = _run(tmp_path, [retried], timelines=timelines, base_checks=RED_BASE)
    assert calls == [f"pr edit 9 -R o/r --remove-label {RETRIED}"]


def test_a_dry_run_does_not_spend_the_hand_back(tmp_path: Path) -> None:
    timelines = {9: _timeline(12)}
    retried = _pr(9, state="BEHIND", labels=(LABEL, RETRIED), checks=[_check("test", "FAILURE", run=77)])
    calls, _ = _run(tmp_path, [retried], timelines=timelines, base_checks=RED_BASE, PR_QUEUE_DRY_RUN="1")
    assert calls == []
    calls, _ = _run(tmp_path, [retried], timelines=timelines, base_checks=RED_BASE)
    assert calls == [f"pr edit 9 -R o/r --remove-label {RETRIED}"]


def test_an_armed_pr_behind_with_the_bases_failures_is_disarmed_not_updated(tmp_path: Path) -> None:
    calls, out = _run(
        tmp_path,
        [_pr(3, armed_min_ago=30, state="BEHIND", checks=[_check("test", "FAILURE", run=77)])],
        base_idle_min=20, arms={3: 30}, base_checks=RED_BASE,
    )
    assert calls == ["pr merge 3 -R o/r --disable-auto"]
    assert "disarming without an update" in out


def test_no_verdict_while_the_prs_other_checks_still_run(tmp_path: Path) -> None:
    # `test` is red on master, but `smoke` may still fail on its own.
    checks = [_check("test", "FAILURE", run=77), _check("smoke", "", run=78, status="IN_PROGRESS")]
    for labels in ((LABEL,), (LABEL, RETRIED)):
        calls, out = _run(tmp_path, [_pr(9, state="BEHIND", labels=labels, checks=checks)],
                          timelines={9: _timeline(12)}, base_checks=RED_BASE)
        assert calls == [], labels
        assert "#9: test also failing" not in out
    assert not (tmp_path / "state" / "approvals.base-red-handbacks").exists()


def test_an_unreadable_hand_back_record_keeps_the_marker(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads any file")
    record = tmp_path / "state" / "approvals.base-red-handbacks"
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text("7 2026-12-31T00:00:00Z\n")
    record.chmod(0)
    try:
        calls, _ = _run(
            tmp_path,
            [_pr(9, state="BEHIND", labels=(LABEL, RETRIED), checks=[_check("test", "FAILURE", run=77)])],
            timelines={9: _timeline(12)}, base_checks=RED_BASE,
        )
        assert calls == []
    finally:
        record.chmod(0o600)
    assert record.read_text() == "7 2026-12-31T00:00:00Z\n"


def test_a_declared_draft_waits_for_the_base_before_the_infra_lane(tmp_path: Path) -> None:
    calls, out = _run(
        tmp_path,
        [_declared(checks=[_check("macos platform tests", "CANCELLED", run=77)])],
        timelines={1: _declaration()},
        base_checks=[_base_run("macos platform tests")],
    )
    assert calls == []
    assert "#1 declared ready; macos platform tests also failing on master" in out
    assert "runner" not in out


def test_the_notice_says_whether_the_queue_will_update_the_pr(tmp_path: Path) -> None:
    timelines = {9: _timeline(12)}
    plain = _pr(9, state="BLOCKED", checks=[_check("test", "FAILURE", run=77)])
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir(); second.mkdir()
    notices = _notices(_run(first, [plain], timelines=timelines, base_checks=RED_BASE, PR_QUEUE_NOTIFY="1")[0])
    assert len(notices) == 1 and "updates this PR once `master` is green" in notices[0]
    retried = _pr(9, state="BEHIND", labels=(LABEL, RETRIED), checks=[_check("test", "FAILURE", run=77)])
    _run(second, [retried], timelines=timelines, base_checks=RED_BASE)  # spends the hand-back
    calls, _ = _run(second, [retried], timelines=timelines, base_checks=RED_BASE, PR_QUEUE_NOTIFY="1")
    notices = _notices(calls)
    assert len(notices) == 1
    assert "base-red-retried" in notices[0] and "will not update this PR by itself" in notices[0]
    assert "updates this PR once" not in notices[0]


def _status(context: str, state: str = "FAILURE") -> dict:
    return {"__typename": "StatusContext", "context": context, "state": state,
            "targetUrl": "https://ci.example/build/1"}


def test_a_status_context_the_base_shares_is_the_bases_too(tmp_path: Path) -> None:
    calls, out = _run(
        tmp_path,
        [_pr(9, state="BLOCKED", checks=[_check("test", "FAILURE", run=77), _status("external-ci")]), _pr(10)],
        timelines={9: _timeline(12), 10: _timeline(8)},
        base_checks=RED_BASE,
        base_statuses=[{"context": "external-ci", "state": "failure"}],
    )
    assert calls == [_arm(10)]
    assert "#9: external-ci, test also failing on master" in out


def test_a_status_context_the_base_does_not_share_keeps_the_old_path(tmp_path: Path) -> None:
    calls, out = _run(
        tmp_path,
        [_pr(9, state="BLOCKED", checks=[_check("test", "FAILURE", run=77), _status("external-ci")])],
        base_checks=RED_BASE,
        base_statuses=[{"context": "external-ci", "state": "success"}],
    )
    assert "also failing on master" not in out
    assert f"pr edit 9 -R o/r --add-label {RETRIED}" in calls


def test_an_unreadable_base_falls_back_to_the_old_rule(tmp_path: Path) -> None:
    calls, out = _run(tmp_path, [_pr(9, state="BLOCKED", checks=[_check("test", "FAILURE", run=77)])],
                      base_checks="unreadable")
    assert calls == [f"pr edit 9 -R o/r --add-label {RETRIED}", "run rerun 77 --failed -R o/r"]
    assert "could not be read; failures are not compared with the base" in out


def test_a_declared_draft_failing_only_with_the_base_is_not_told_to_fix_it(tmp_path: Path) -> None:
    obs_file = tmp_path / "obs.jsonl"
    calls, out = _run(
        tmp_path,
        [_declared(checks=[_check("test", "FAILURE", run=77)])],
        timelines={1: _declaration()},
        base_checks=RED_BASE,
        PR_QUEUE_OBSERVATIONS_FILE=str(obs_file),
    )
    assert calls == []
    assert "#1 declared ready; test also failing on master" in out
    assert "declared ready but checks failed" not in out
    _, obs = _read_obs(obs_file)
    assert [(o["category"], o["reason_key"]) for o in obs] == [("automation_broken", "base-red")]


def test_queued_base_checks_wait_without_spending_merge_retried(tmp_path: Path) -> None:
    # Base-red master just advanced to a fix commit whose CI is still queued:
    # on a non-strict repo reporting UNSTABLE, do not burn merge-retried on old heads.
    obs_file = tmp_path / "obs.jsonl"
    queued_base = [_base_run("test", None, status="queued")]
    calls, out = _run(
        tmp_path,
        [_pr(9, state="UNSTABLE", checks=[_check("test", "FAILURE", run=77)]), _pr(10)],
        timelines={9: _timeline(12), 10: _timeline(8)},
        base_checks=queued_base,
        PR_QUEUE_OBSERVATIONS_FILE=str(obs_file),
    )
    assert calls == [_arm(10)]
    assert "#9: test still pending on master" in out
    _, obs = _read_obs(obs_file)
    assert any(o["pr_number"] == 9 and o["category"] == "automation_broken" and o["reason_key"] == "base-pending" for o in obs)


def test_cancelled_plus_queued_base_check_still_counts_as_pending(tmp_path: Path) -> None:
    base = [
        _base_run("test", "cancelled", started="2027-01-01T00:10:00Z"),
        _base_run("test", None, status="queued", started="2027-01-01T00:20:00Z"),
    ]
    calls, out = _run(
        tmp_path,
        [_pr(9, state="UNSTABLE", checks=[_check("test", "FAILURE", run=77)]), _pr(10)],
        timelines={9: _timeline(12), 10: _timeline(8)},
        base_checks=base,
    )
    assert calls == [_arm(10)]
    assert "#9: test still pending on master" in out


def test_mixed_base_red_and_base_pending_waits_without_retry(tmp_path: Path) -> None:
    base = [_base_run("test", "failure"), _base_run("lint", None, status="in_progress")]
    calls, out = _run(
        tmp_path,
        [_pr(9, state="UNSTABLE", checks=[_check("test", "FAILURE", run=77), _check("lint", "FAILURE", run=78)]), _pr(10)],
        timelines={9: _timeline(12), 10: _timeline(8)},
        base_checks=base,
    )
    assert calls == [_arm(10)]
    assert "#9: lint, test still pending on master" in out


def test_pending_base_with_unrelated_pr_failure_still_retries(tmp_path: Path) -> None:
    queued_base = [_base_run("test", None, status="queued")]
    calls, out = _run(
        tmp_path,
        [_pr(9, state="UNSTABLE", checks=[_check("test", "FAILURE", run=77), _check("smoke", "FAILURE", run=78)])],
        base_checks=queued_base,
    )
    assert calls == [
        f"pr edit 9 -R o/r --add-label {RETRIED}",
        "run rerun 77 --failed -R o/r",
        "run rerun 78 --failed -R o/r",
    ]
    assert "still pending on master" not in out


def test_pending_base_status_context_waits_without_retry(tmp_path: Path) -> None:
    calls, out = _run(
        tmp_path,
        [_pr(9, state="UNSTABLE", checks=[_status("external-ci")]), _pr(10)],
        timelines={9: _timeline(12), 10: _timeline(8)},
        base_statuses=[{"context": "external-ci", "state": "pending"}],
    )
    assert calls == [_arm(10)]
    assert "#9: external-ci still pending on master" in out


def test_unnamed_failing_status_does_not_match_pending_base(tmp_path: Path) -> None:
    calls, out = _run(
        tmp_path,
        [_pr(9, state="UNSTABLE", checks=[_status(""), _status("external-ci")])],
        base_statuses=[{"context": "external-ci", "state": "pending"}],
    )
    assert "still pending on master" not in out
    assert "not Actions runs" in out


def test_declared_draft_waits_while_base_checks_are_pending(tmp_path: Path) -> None:
    obs_file = tmp_path / "obs.jsonl"
    calls, out = _run(
        tmp_path,
        [_declared(checks=[_check("test", "FAILURE", run=77)])],
        timelines={1: _declaration()},
        base_checks=[_base_run("test", None, status="queued")],
        PR_QUEUE_NOTIFY="1",
        PR_QUEUE_OBSERVATIONS_FILE=str(obs_file),
    )
    assert calls == []
    assert _notices(calls) == []
    assert "#1 declared ready; test still pending on master" in out
    _, obs = _read_obs(obs_file)
    assert [(o["category"], o["reason_key"]) for o in obs] == [("automation_broken", "base-pending")]


def test_armed_behind_pr_disarms_without_update_while_base_pending(tmp_path: Path) -> None:
    calls, out = _run(
        tmp_path,
        [_pr(3, armed_min_ago=30, state="BEHIND", checks=[_check("test", "FAILURE", run=77)])],
        base_idle_min=20, arms={3: 30}, base_checks=[_base_run("test", None, status="queued")],
    )
    assert calls == ["pr merge 3 -R o/r --disable-auto"]
    assert "still pending on master; disarming without an update" in out


def test_unstable_failing_pr_behind_green_base_updates_instead_of_retrying(tmp_path: Path) -> None:
    # Non-strict repo: GitHub reports UNSTABLE (not BEHIND) when behind master with a failing check.
    behind_compare = {
        "status": "diverged",
        "behind_by": 1,
        "merge_base_commit": {"sha": "older-base"},
        "files": [{"filename": "f", "status": "modified", "sha": "b1", "patch": "@@ -1 +1 @@\n+x"}],
    }
    calls, out = _run(
        tmp_path,
        [_pr(9, head="old9", state="UNSTABLE", checks=[_check("test", "FAILURE", run=77)]), _pr(10)],
        timelines={9: _timeline(12), 10: _timeline(8)},
        base_checks=[_base_run("test", "success")],
        compares={"old9": behind_compare},
        PR_QUEUE_REQUIRED_CHECKS="",
    )
    assert calls == ["api -X PUT repos/o/r/pulls/9/update-branch -f expected_head_sha=old9"]
    assert "#9 updating before arming" in out


def test_unstable_failing_required_check_behind_green_base_updates_instead_of_skipping(tmp_path: Path) -> None:
    # Even when the failing check itself is in PR_QUEUE_REQUIRED_CHECKS, an unretried
    # behind PR must update onto green master rather than skipping without update or retry.
    behind_compare = {
        "status": "diverged",
        "behind_by": 1,
        "merge_base_commit": {"sha": "older-base"},
        "files": [{"filename": "f", "status": "modified", "sha": "b1", "patch": "@@ -1 +1 @@\n+x"}],
    }
    calls, out = _run(
        tmp_path,
        [_pr(9, head="old9", state="UNSTABLE", checks=[_check("test", "FAILURE", run=77)]), _pr(10)],
        timelines={9: _timeline(12), 10: _timeline(8)},
        base_checks=[_base_run("test", "success")],
        compares={"old9": behind_compare},
        PR_QUEUE_REQUIRED_CHECKS="test review",
    )
    assert calls == ["api -X PUT repos/o/r/pulls/9/update-branch -f expected_head_sha=old9"]
    assert "#9 updating before arming" in out

    # If `review` itself is NEUTRAL (unreviewed), do not auto-update; skip and request review.
    unrev = tmp_path / "unrev"
    unrev.mkdir()
    calls, out = _run(
        unrev,
        [_pr(9, head="old9", state="UNSTABLE", review="NEUTRAL", checks=[_check("test", "FAILURE", run=77)]), _pr(10)],
        timelines={9: _timeline(12), 10: _timeline(8)},
        base_checks=[_base_run("test", "success")],
        compares={"old9": behind_compare},
        PR_QUEUE_REQUIRED_CHECKS="test review",
    )
    assert "api -X PUT repos/o/r/pulls/9/update-branch -f expected_head_sha=old9" not in calls
    assert _arm(10) in calls
    assert "review=NEUTRAL" in out


def test_unstable_failing_pr_already_retried_behind_green_base_does_not_update(tmp_path: Path) -> None:
    behind_compare = {
        "status": "diverged",
        "behind_by": 2,
        "merge_base_commit": {"sha": "older-base"},
        "files": [{"filename": "f", "status": "modified", "sha": "b1", "patch": "@@ -1 +1 @@\n+x"}],
    }
    calls, out = _run(
        tmp_path,
        [_pr(9, head="old9", state="UNSTABLE", labels=(LABEL, RETRIED), checks=[_check("test", "FAILURE", run=77)]), _pr(10)],
        timelines={9: _timeline(12), 10: _timeline(8)},
        base_checks=[_base_run("test", "success")],
        compares={"old9": behind_compare},
        PR_QUEUE_REQUIRED_CHECKS="",
    )
    assert calls == [_arm(10)]
    assert "still failing after one retry" in out


def test_unstable_failing_pr_at_current_base_still_retries(tmp_path: Path) -> None:
    up_to_date_compare = {
        "status": "ahead",
        "behind_by": 0,
        "files": [{"filename": "f", "status": "modified", "sha": "b1", "patch": "@@ -1 +1 @@\n+x"}],
    }
    calls, _ = _run(
        tmp_path,
        [_pr(9, head="cur9", state="UNSTABLE", checks=[_check("test", "FAILURE", run=77)])],
        base_checks=[_base_run("test", "success")],
        compares={"cur9": up_to_date_compare},
        PR_QUEUE_REQUIRED_CHECKS="",
    )
    assert calls == [f"pr edit 9 -R o/r --add-label {RETRIED}", "run rerun 77 --failed -R o/r"]


# --- declared readiness ----------------------------------------------------------

READY = "ready-when-validated"
REQUESTED = "review-requested"
FIX = "Classification: fix"
PROMOTE = ["pr ready 1 -R o/r", f"pr edit 1 -R o/r --add-label {LABEL}", f"pr edit 1 -R o/r --remove-label {READY}"]
WITHDRAW = f"pr edit 1 -R o/r --remove-label {LABEL}"


def _declared(number: int = 1, *, labels: tuple[str, ...] = (READY, REQUESTED), body: str = FIX, **kw) -> dict:
    kw.setdefault("draft", True)
    return _pr(number, labels=labels, body=body, **kw)


def _declaration(declared_min_ago: float = 5, pushed_min_ago: float | None = 20,
                 approved_min_ago: float | None = 0, updater_min_ago: float | None = None) -> list:
    events = _timeline(labelled_min_ago=approved_min_ago, pushed_min_ago=pushed_min_ago,
                       updater_min_ago=updater_min_ago)
    events.append({"event": "labeled", "label": {"name": READY}, "created_at": _iso(declared_min_ago)})
    return events


def _state(tmp_path: Path, suffix: str = "") -> str:
    path = tmp_path / "state" / f"approvals{suffix}"
    return path.read_text() if path.exists() else ""


def test_a_declared_draft_is_promoted_once_ci_and_review_pass(tmp_path: Path) -> None:
    calls, _ = _run(tmp_path, [_declared()], timelines={1: _declaration()})
    assert calls == PROMOTE
    # The declaration and the approval it became are both pinned to the validated head.
    assert _state(tmp_path, ".declared").split()[:2] == ["1", "sha1"]
    assert _state(tmp_path).split()[:2] == ["1", "sha1"]


def test_a_promoted_draft_is_not_armed_in_the_tick_that_promoted_it(tmp_path: Path) -> None:
    calls, _ = _run(tmp_path, [_declared()], timelines={1: _declaration()})
    assert calls == PROMOTE
    assert not any(" --auto " in call for call in calls)


def test_an_approval_that_cannot_be_pinned_is_withdrawn(tmp_path: Path) -> None:
    # No approval label event can be read back, so nothing says which head it covers.
    calls, out = _run(tmp_path, [_declared()], timelines={1: _declaration(approved_min_ago=None)})
    assert calls == [*PROMOTE[:2], WITHDRAW]
    assert "could not be pinned" in out
    assert _state(tmp_path) == ""


def test_an_unfinished_promotion_is_finished_or_withdrawn_never_repinned(tmp_path: Path) -> None:
    both = _declared(labels=(READY, REQUESTED, LABEL), draft=False)
    # The approval was never pinned: withdrawn, and the approvals step does not pin or arm it.
    calls, _ = _run(tmp_path, [both], timelines={1: _declaration()})
    assert calls == [WITHDRAW]
    assert _state(tmp_path) == ""
    # Pinned by the promotion that stopped: only the declaration label is left to remove.
    declared = {1: _declaration()}
    assert _run(tmp_path, [_declared()], timelines=declared, fail=(f"--remove-label {READY}",))[0] == PROMOTE
    calls, _ = _run(tmp_path, [both], timelines=declared)
    assert calls == [PROMOTE[2]]
    # An older approval on a PR that has since moved, or gone back to draft, is not this promotion.
    for stale in (_declared(labels=(READY, REQUESTED, LABEL), draft=False, head="pushed"),
                  _declared(labels=(READY, REQUESTED, LABEL), draft=True)):
        calls, _ = _run(tmp_path, [stale], timelines=declared)
        assert calls == [WITHDRAW]
    # A hold added while the promotion was unfinished wins over finishing it.
    held = _declared(labels=(READY, REQUESTED, LABEL, "automerge-hold"), draft=False)
    calls, out = _run(tmp_path, [held], timelines=declared)
    assert calls == [WITHDRAW]
    assert "during its promotion" in out


def _promote(n: int) -> list[str]:
    return [f"pr ready {n} -R o/r", f"pr edit {n} -R o/r --add-label {LABEL}", f"pr edit {n} -R o/r --remove-label {READY}"]


def test_declared_drafts_past_the_deadline_wait_and_the_queue_still_arms(tmp_path: Path) -> None:
    # A tick killed inside the declared step pinned and armed nothing for
    # 9 hours on 2026-11-28; past the deadline the step stops and steps 1-4 run.
    # One draft is always worked, so the step is never starved outright.
    calls, out = _run(
        tmp_path,
        [_declared(1), _declared(3), _pr(2)],
        timelines={1: _declaration(), 3: _declaration(), 2: _timeline(10)},
        PR_QUEUE_DECLARED_DEADLINE_SEC="0",
    )
    assert calls == [*PROMOTE, _arm(2)]
    assert "1 declared draft(s) left for the next tick" in out
    assert "3" not in {line.split()[0] for line in _state(tmp_path, ".declared").splitlines()}
    # The next tick takes it first: #1 had its turn last tick, #3 has had none.
    calls, _ = _run(tmp_path, [_declared(1), _declared(3)],
                    timelines={1: _declaration(), 3: _declaration()}, PR_QUEUE_DECLARED_DEADLINE_SEC="0")
    assert calls == _promote(3)


def test_a_draft_never_worked_goes_before_one_worked_recently(tmp_path: Path) -> None:
    # A new declaration's pin window is running; one worked last tick can wait.
    state = tmp_path / "state"
    state.mkdir()
    (state / "approvals.declared-turns").write_text("2 sha2 1900000000\n")
    calls, _ = _run(
        tmp_path,
        [_declared(2), _declared(1)],
        timelines={1: _declaration(), 2: _declaration()},
    )
    assert calls[:3] == _promote(1)


def test_a_declaration_that_cannot_be_pinned_does_not_keep_the_only_turn(tmp_path: Path) -> None:
    # Codex P1 on #3441: an expired, never-pinned declaration is refused without
    # a pin, so it must not stay first and starve the drafts behind it.
    timelines = {1: _declaration(declared_min_ago=60, pushed_min_ago=90), 3: _declaration()}
    _, out = _run(tmp_path, [_declared(1), _declared(3)], timelines=timelines,
                  PR_QUEUE_DECLARED_DEADLINE_SEC="0")
    assert "#1 declaration" in out and "never pinned" in out and "#3 " not in out
    calls, _ = _run(tmp_path, [_declared(1), _declared(3)], timelines=timelines,
                    PR_QUEUE_DECLARED_DEADLINE_SEC="0")
    assert calls == _promote(3)


def test_a_draft_renewed_on_a_new_head_goes_first_again(tmp_path: Path) -> None:
    # Codex P2 on #3441: turns are per head, so a renewal after a push is not
    # left behind drafts worked longer ago while its pin window runs.
    state = tmp_path / "state"
    state.mkdir()
    (state / "approvals.declared-turns").write_text("1 sha1 1000\n2 oldsha2 1900000000\n")
    calls, _ = _run(
        tmp_path,
        [_declared(1), _declared(2)],
        timelines={1: _declaration(), 2: _declaration()},
        PR_QUEUE_DECLARED_DEADLINE_SEC="0",
    )
    assert calls == _promote(2)


def test_a_draft_renewed_on_the_same_head_goes_first_again(tmp_path: Path) -> None:
    # Codex P2 on #3441 (fourth round): a same-head renewal updates the PR, and
    # an update after the draft's last turn puts it back at the front.
    state = tmp_path / "state"
    state.mkdir()
    worked_at = int(time.time()) - 600
    (state / "approvals.declared-turns").write_text(f"1 sha1 1000\n2 sha2 {worked_at}\n")
    renewed = _declared(2)
    renewed["updatedAt"] = _iso(1)
    calls, _ = _run(tmp_path, [_declared(1), renewed], timelines={1: _declaration(), 2: _declaration()},
                    PR_QUEUE_DECLARED_DEADLINE_SEC="0")
    assert calls == _promote(2)
    # Not updated since its turn: it waits behind the draft worked longer ago.
    stale = _declared(2)
    stale["updatedAt"] = _iso(20)
    (state / "approvals.declared-turns").write_text(f"1 sha1 1000\n2 sha2 {worked_at}\n")
    calls, _ = _run(tmp_path, [_declared(1), stale], timelines={1: _declaration(), 2: _declaration()},
                    PR_QUEUE_DECLARED_DEADLINE_SEC="0")
    assert calls == _promote(1)


def test_an_unpinnable_declaration_never_starves_a_pinned_draft(tmp_path: Path) -> None:
    # Codex P1 on #3441 (second round): an expired declaration is never pinned,
    # so a rule that favoured unpinned drafts kept it first for ever. Only the
    # last turn decides: #1 was worked recently, #3 long ago.
    state = tmp_path / "state"
    state.mkdir()
    (state / "approvals.declared-turns").write_text(f"1 sha1 {int(time.time()) - 100}\n3 sha3 1000\n")
    timelines = {1: _declaration(declared_min_ago=60, pushed_min_ago=90), 3: _declaration()}
    calls, _ = _run(tmp_path, [_declared(1), _declared(3)], timelines=timelines,
                    PR_QUEUE_DECLARED_DEADLINE_SEC="0")
    assert calls == _promote(3)


def test_known_declarations_take_turns_whatever_the_tick_interval(tmp_path: Path) -> None:
    # Codex P1 on #3441: a wall-clock rotation repeats when the tick interval
    # divides it. The recorded turns decide, oldest first, whatever the list order.
    state = tmp_path / "state"
    state.mkdir()
    (state / "approvals.declared-turns").write_text("2 sha2 1000\n4 sha4 2000\n6 sha6 3000\n")
    prs = [_declared(n) for n in (6, 4, 2)]
    # Pending checks: each draft is examined and left waiting, nothing promoted.
    for pr in prs:
        pr["statusCheckRollup"] = [_check("test", status="IN_PROGRESS", conclusion=None)]
    timelines = {n: _declaration() for n in (2, 4, 6)}
    worked = []
    for _ in range(3):
        _, out = _run(tmp_path, prs, timelines=timelines, PR_QUEUE_DECLARED_DEADLINE_SEC="0")
        worked.append([n for n in (2, 4, 6) if f"#{n} " in out])
    assert worked == [[2], [4], [6]]


def test_the_steps_own_writes_and_clock_skew_do_not_reset_a_turn(tmp_path: Path) -> None:
    # Antigravity finding on #3441: a notice or label this step writes lands
    # after the turn's start; the turn is closed after the work, and an update
    # within DECLARED_TURN_SLACK_SEC of it is still that turn.
    state = tmp_path / "state"
    state.mkdir()
    worked_at = int(time.time()) - 600
    (state / "approvals.declared-turns").write_text(f"1 sha1 1000\n2 sha2 {worked_at}\n")
    own_write = _declared(2)
    own_write["updatedAt"] = datetime.fromtimestamp(worked_at + 30, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    calls, _ = _run(tmp_path, [own_write, _declared(1)], timelines={1: _declaration(), 2: _declaration()},
                    PR_QUEUE_DECLARED_DEADLINE_SEC="0")
    assert calls == _promote(1)
    # The turn is recorded at its start and again when the step moves on, after
    # its writes (the third line is the earlier turn, kept by compaction).
    lines = [line.split() for line in _state(tmp_path, ".declared-turns").splitlines()]
    assert [line[:2] for line in lines].count(["1", "sha1"]) == 3
    assert int(lines[-1][2]) >= int(lines[-2][2])


def test_turns_are_kept_only_for_drafts_declared_now(tmp_path: Path) -> None:
    # Antigravity finding on #3441: the turns file feeds a jq argument, so it
    # must not grow with every PR ever declared.
    state = tmp_path / "state"
    state.mkdir()
    (state / "approvals.declared-turns").write_text(
        "".join(f"{n} sha{n} {1000 + n}\n" for n in range(100, 3100)))
    _run(tmp_path, [_declared(1), _declared(150)], timelines={1: _declaration(), 150: _declaration()})
    kept = {line.split()[0] for line in _state(tmp_path, ".declared-turns").splitlines()}
    assert kept == {"1", "150"}


def test_a_bad_turns_line_or_unreadable_file_never_erases_the_turns(tmp_path: Path) -> None:
    # Antigravity finding on #3441: compaction ran after a failed read and
    # emptied the file. A malformed line is skipped; an unreadable file is kept.
    state = tmp_path / "state"
    state.mkdir()
    turns = state / "approvals.declared-turns"
    turns.write_text("1 sha1 0123\n2 sha2 1000\n")
    _run(tmp_path, [_declared(1), _declared(2)], timelines={1: _declaration(), 2: _declaration()},
         PR_QUEUE_DECLARED_DEADLINE_SEC="0")
    assert "2 sha2 1000" in turns.read_text()
    if os.geteuid() != 0:
        turns.write_text("2 sha2 1000\n")
        turns.chmod(0)
        try:
            _run(tmp_path, [_declared(1), _declared(2)], timelines={1: _declaration(), 2: _declaration()},
                 PR_QUEUE_DECLARED_DEADLINE_SEC="0")
            turns.chmod(0o600)
            assert turns.read_text().startswith("2 sha2 1000\n")
        finally:
            turns.chmod(0o600)


@pytest.mark.parametrize("value", ["soon", "-5", "1.5"])
def test_a_malformed_declared_deadline_does_nothing(tmp_path: Path, value: str) -> None:
    calls, out = _run(tmp_path, [_declared(1), _pr(2)], timelines={1: _declaration()},
                      PR_QUEUE_DECLARED_DEADLINE_SEC=value, expect_rc=1)
    assert calls == []
    assert "must be a whole number of seconds" in out
    # Rejected before anything is read or written (Antigravity finding on #3441).
    assert not (tmp_path / "state").exists() or not any((tmp_path / "state").iterdir())
    assert not (tmp_path / "gh" / "listed_once").exists()


def test_review_is_required_on_the_declared_route_even_where_it_is_advisory(tmp_path: Path) -> None:
    for review in ("NEUTRAL", "ACTION_REQUIRED", None):
        calls, out = _run(tmp_path, [_declared(review=review)], timelines={1: _declaration()},
                          PR_QUEUE_REQUIRED_CHECKS="")
        assert calls == [], review
        assert "waiting on review=" in out


def test_a_declared_draft_gets_its_review_requested_once(tmp_path: Path) -> None:
    calls, _ = _run(tmp_path, [_declared(labels=(READY,), review="NEUTRAL")], timelines={1: _declaration()})
    assert calls == [f"pr edit 1 -R o/r --add-label {REQUESTED}"]
    calls, _ = _run(tmp_path, [_declared(review="NEUTRAL")], timelines={1: _declaration()})
    assert calls == []


def test_a_review_hold_is_not_overridden_by_a_declaration(tmp_path: Path) -> None:
    calls, out = _run(tmp_path, [_declared(labels=(READY, "no-auto-review"), review="NEUTRAL")],
                      timelines={1: _declaration()})
    assert calls == []
    assert "no review is requested" in out


@pytest.mark.parametrize(
    "checks",
    [
        [_check("test", "FAILURE")],
        [_check("test", "", status="IN_PROGRESS")],
        [_check("test"), _check("scope", "ACTION_REQUIRED")],
        [],  # CI has not reported: nothing failing is not something passing
    ],
)
def test_a_declared_draft_waits_for_ci_on_its_head(tmp_path: Path, checks: list[dict]) -> None:
    calls, _ = _run(tmp_path, [_declared(checks=checks)], timelines={1: _declaration()})
    assert calls == []


def test_failed_ci_is_reported_as_failed_not_as_still_waiting(tmp_path: Path) -> None:
    calls, out = _run(tmp_path, [_declared(checks=[_check("test", "FAILURE")])], timelines={1: _declaration()})
    assert calls == []
    assert "checks failed on" in out


def test_failed_ci_and_conflicts_are_reported_while_review_is_still_out(tmp_path: Path) -> None:
    failing = _declared(checks=[_check("test", "FAILURE")], review="NEUTRAL")
    calls, out = _run(tmp_path, [failing], timelines={1: _declaration()})
    assert calls == [] and "checks failed on" in out
    calls, out = _run(tmp_path, [_declared(mergeable="CONFLICTING", review="NEUTRAL")], timelines={1: _declaration()})
    assert calls == [] and "CONFLICTING" in out


def test_a_draft_already_reviewed_is_promoted_without_a_review_request(tmp_path: Path) -> None:
    # Reviewed before it was declared: nothing to request, and a review hold has nothing left to hold.
    for labels in ((READY,), (READY, "no-auto-review")):
        calls, out = _run(tmp_path, [_declared(labels=labels)], timelines={1: _declaration()})
        assert calls == PROMOTE, labels
        assert "no review is requested" not in out


def test_a_push_after_the_declaration_lapses_it(tmp_path: Path) -> None:
    calls, out = _run(tmp_path, [_declared()], timelines={1: _declaration(declared_min_ago=10, pushed_min_ago=2)})
    assert calls == []
    assert f"remove and re-add {READY}" in out


def test_a_changed_diff_lapses_the_declaration_but_a_base_update_does_not(tmp_path: Path) -> None:
    declared = {1: _declaration()}  # one label event: a pin belongs to the label it was made under
    pending = [_check("test", "", status="IN_PROGRESS")]
    calls, _ = _run(tmp_path, [_declared(checks=pending)], timelines=declared)
    assert calls == [] and _state(tmp_path, ".declared").split()[:2] == ["1", "sha1"]
    # A different head with different content: not what was declared.
    calls, out = _run(tmp_path, [_declared(head="other")], timelines=declared)
    assert calls == []
    assert "changed since its declaration" in out
    # A base update moves the head and leaves the PR's own lines alone.
    same = {"files": [{"filename": "f", "status": "modified", "sha": "bsha1", "patch": "@@ -1 +1 @@\n+sha1"}]}
    calls, _ = _run(tmp_path, [_declared(head="updated")], timelines=declared, compares={"updated": same})
    assert calls == PROMOTE


def test_an_old_declaration_nobody_pinned_must_be_renewed(tmp_path: Path) -> None:
    calls, out = _run(tmp_path, [_declared()], timelines={1: _declaration(declared_min_ago=60, pushed_min_ago=90)})
    assert calls == []
    assert "was never pinned" in out


def _seen_by_gate(tmp_path: Path, min_ago: float | None, *, pr: int = 1, head: str = "sha1",
                  app: str = "github-actions", run_head: str | None = None) -> None:
    """The review gate's tagged check run for <pr> on <head>, first posted <min_ago>."""
    d = tmp_path / "gh"
    d.mkdir(exist_ok=True)
    run = {"name": "review", "external_id": f"unitares-review:{pr}:{head}", "head_sha": run_head or head,
           "app": {"slug": app}, "status": "completed", "conclusion": "success",
           "output": {"title": "clean (codex, antigravity)"}}
    if min_ago is not None:
        run["started_at"] = run["completed_at"] = _iso(min_ago)
    (d / f"checkruns_{head}.json").write_text(json.dumps({"check_runs": [run]}))


def test_a_late_label_is_pinned_when_its_head_provably_predates_it(tmp_path: Path) -> None:
    # The queue was down for an hour; GitHub saw this head on this PR before the label.
    _seen_by_gate(tmp_path, 90)
    timeline = [*_timeline(60, 120), {"event": "ready_for_review", "created_at": _iso(61)}]
    calls, out = _run(tmp_path, [_pr(1)], timelines={1: timeline})
    assert calls == [_arm(1)]
    assert "first seen 60m late" in out
    assert _state(tmp_path).split()[:2] == ["1", "sha1"]
    # The pin is an ordinary one: a later change is stale.
    calls, out = _run(tmp_path, [_pr(1, head="sha9")], timelines={1: timeline})
    assert calls == [] and "changed since its approval" in out


def test_a_late_declaration_is_pinned_and_promoted_on_the_same_proof(tmp_path: Path) -> None:
    _seen_by_gate(tmp_path, 80)
    calls, out = _run(tmp_path, [_declared()], timelines={1: _declaration(declared_min_ago=60, pushed_min_ago=90)})
    assert calls == PROMOTE
    assert "first seen 60m late" in out
    assert _state(tmp_path, ".declared").split()[:2] == ["1", "sha1"]
    assert _state(tmp_path).split()[:2] == ["1", "sha1"]


@pytest.mark.parametrize("event", [
    "head_ref_force_pushed", "head_ref_restored", "base_ref_changed",
    "automatic_base_change_succeeded", "convert_to_draft", "reopened",
])
def test_a_late_label_lapses_when_the_pr_moved_after_it(tmp_path: Path, event: str) -> None:
    _seen_by_gate(tmp_path, 90)
    calls, out = _run(tmp_path, [_pr(1)], timelines={1: [*_timeline(60, 120), {"event": event, "created_at": _iso(30)}]})
    assert calls == [] and "was never pinned" in out
    assert _state(tmp_path) == ""


def test_a_late_label_ignores_moves_before_it_but_not_ambiguous_ones(tmp_path: Path) -> None:
    _seen_by_gate(tmp_path, 90)
    timeline = _timeline(60, 120)
    same_second = {"event": "head_ref_force_pushed", "created_at": timeline[-1]["created_at"]}
    for extra in (same_second, {"event": "base_ref_changed"}):
        calls, out = _run(tmp_path, [_pr(1)], timelines={1: [*timeline, extra]})
        assert calls == [] and "was never pinned" in out
    # A base update after the label, too, leaves it lapsed.
    calls, out = _run(tmp_path, [_pr(1)], timelines={1: _timeline(60, 120, updater_min_ago=30)})
    assert calls == [] and "was never pinned" in out
    calls, _ = _run(tmp_path, [_pr(1)], timelines={1: [*timeline, {"event": "base_ref_changed", "created_at": _iso(100)}]})
    assert calls == [_arm(1)]


def test_a_late_label_lapses_when_its_head_was_rewound_before_it(tmp_path: Path) -> None:
    # Seen at sha1, force-pushed back to an ancestor, labelled, then fast-forwarded to sha1.
    _seen_by_gate(tmp_path, 90)
    timeline = _timeline(60, 120)
    for ago in (75, 93):  # after the sighting, and while the gate may have been running
        back = {"event": "head_ref_force_pushed", "created_at": _iso(ago), "commit_id": "sha0"}
        calls, out = _run(tmp_path, [_pr(1)], timelines={1: [*timeline, back]})
        assert calls == [] and "was never pinned" in out
    # The force push that put sha1 there, and an older rewrite, are no obstacle.
    onto = {"event": "head_ref_force_pushed", "created_at": _iso(91), "commit_id": "sha1"}
    older = {"event": "head_ref_force_pushed", "created_at": _iso(200), "commit_id": "sha0"}
    calls, _ = _run(tmp_path, [_pr(1)], timelines={1: [*timeline, onto, older]})
    assert calls == [_arm(1)]


@pytest.mark.parametrize("seen", [
    {"min_ago": 50},                          # first seen after the label
    {"min_ago": None},                        # no server time
    {"min_ago": 90, "app": "someone-else"},   # not written by Actions
    {"min_ago": 90, "run_head": "sha2"},
    {"min_ago": 90, "pr": 2},                 # another PR on the same commit
])
def test_a_late_label_lapses_without_proof_for_this_pr_and_head(tmp_path: Path, seen: dict) -> None:
    _seen_by_gate(tmp_path, **seen)
    calls, out = _run(tmp_path, [_pr(1)], timelines={1: _timeline(60, 120)})
    assert calls == [] and "was never pinned" in out
    assert _state(tmp_path) == ""


@pytest.mark.parametrize("limit", ["0", "30"])
def test_late_pinning_can_be_bounded_or_turned_off(tmp_path: Path, limit: str) -> None:
    _seen_by_gate(tmp_path, 90)
    calls, out = _run(tmp_path, [_pr(1)], timelines={1: _timeline(60, 120)}, PR_QUEUE_LATE_PIN_MAX_MIN=limit)
    assert calls == [] and "was never pinned" in out


def test_late_pinning_skips_forks_and_retries_unreadable_proof(tmp_path: Path) -> None:
    _seen_by_gate(tmp_path, 90)
    calls, out = _run(tmp_path, [_pr(1, fork=True)], timelines={1: _timeline(60, 120)})
    assert calls == [] and "was never pinned" in out
    (tmp_path / "gh" / "checkruns_sha1.fail").write_text("")
    calls, out = _run(tmp_path, [_pr(1)], timelines={1: _timeline(60, 120)})
    assert calls == [] and "retried next tick" in out and "was never pinned" not in out
    calls, out = _run(tmp_path, [_declared()], timelines={1: _declaration(declared_min_ago=60, pushed_min_ago=90)})
    assert calls == [] and "retried next tick" in out and "was never pinned" not in out
    (tmp_path / "gh" / "checkruns_sha1.fail").unlink()
    calls, _ = _run(tmp_path, [_pr(1)], timelines={1: _timeline(60, 120)})
    assert calls == [_arm(1)]
    _run(tmp_path, [_pr(1)], expect_rc=1, PR_QUEUE_LATE_PIN_MAX_MIN="soon")


def _review_cap_check(tmp_path: Path, body: str, *, sha: str = "sha1", pr_num: int = 1,
                      capability: bool = True, conclusion: str = "success",
                      title: str = "clean (codex, antigravity)") -> None:
    import hashlib
    body_sha = hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]
    marker = f"<!-- unitares-review-check body_sha256={body_sha} capability={'1' if capability else '0'} -->"
    d = tmp_path / "gh"
    d.mkdir(exist_ok=True)
    (d / f"checkruns_{sha}.json").write_text(json.dumps({
        "check_runs": [{
            "name": "review",
            "external_id": f"unitares-review:{pr_num}:{sha}",
            "status": "completed",
            "conclusion": conclusion,
            "started_at": "2026-01-01T00:00:00Z",
            "completed_at": "2026-01-01T00:01:00Z",
            "output": {"title": title, "summary": f"{title}\n\n{marker}"},
        }]
    }))


@pytest.mark.parametrize(
    "body",
    [
        "Classification: capability",
        "class: `capability`",
    ],
)
def test_a_capability_draft_on_a_two_family_path_is_promoted(tmp_path: Path, body: str) -> None:
    _review_policy(tmp_path, "f")
    _review_cap_check(tmp_path, body)
    calls, _ = _run(tmp_path, [_declared(body=body)], timelines={1: _declaration()})
    assert calls == PROMOTE


def test_a_capability_draft_outside_two_family_paths_or_waived_is_not_promoted(tmp_path: Path) -> None:
    calls, out = _run(tmp_path, [_declared(body="Classification: capability")], timelines={1: _declaration()})
    assert calls == []
    assert "outside two-family review paths" in out

    _review_policy(tmp_path, "f")
    _review_cap_check(
        tmp_path,
        "Classification: capability",
        sha="sha1",
        title="second family waived by the operator (2 changed line(s) on f; have: openai): tiny",
    )
    calls, out = _run(tmp_path, [_declared(body="Classification: capability")], timelines={1: _declaration()})
    assert calls == []
    assert "passed on an operator waiver" in out


@pytest.mark.parametrize(
    "body",
    [
        "",
        # Conflicting classifications in the same body are refused.
        "Classification: capability\n\nThe earlier proposal used Classification: fix.",
        "Classification: fix\n\nClassification: capability",
    ],
)
def test_an_unclassified_or_conflicting_pr_is_not_promoted(tmp_path: Path, body: str) -> None:
    calls, out = _run(tmp_path, [_declared(body=body)], timelines={1: _declaration()})
    assert calls == []
    assert "without a single Classification: fix or capability" in out


@pytest.mark.parametrize(
    "pr",
    [
        _declared(labels=(READY, REQUESTED, "governance-sensitive")),
        _declared(labels=(READY, REQUESTED, "operator-armed")),
        _declared(labels=(READY, REQUESTED, "automerge-hold")),
        _declared(fork=True),
        _declared(base="claude/parent"),
        _declared(mergeable="CONFLICTING"),
        _declared(mergeable="UNKNOWN"),
        _declared(labels=(REQUESTED,)),  # an undeclared draft is never touched
    ],
)
def test_held_reserved_stacked_conflicting_and_undeclared_drafts_stay_drafts(tmp_path: Path, pr: dict) -> None:
    calls, _ = _run(tmp_path, [pr], timelines={1: _declaration()})
    assert calls == []


def test_a_sensitive_diff_is_never_promoted(tmp_path: Path) -> None:
    manifest = tmp_path / "sensitive.tsv"
    manifest.write_text("f\t-\tan enforcement constant\n")
    calls, out = _run(tmp_path, [_declared()], timelines={1: _declaration()},
                      PR_QUEUE_SENSITIVITY_MANIFEST=str(manifest))
    assert calls == []
    assert "governance-sensitive surface" in out


def test_a_head_that_moved_during_the_tick_is_not_promoted(tmp_path: Path) -> None:
    d = tmp_path / "gh"
    d.mkdir()
    (d / "live_1.json").write_text(json.dumps({"headRefOid": "pushed", "labels": [{"name": READY}]}))
    calls, out = _run(tmp_path, [_declared()], timelines={1: _declaration()})
    assert calls == []
    assert "not promoted" in out
    (d / "live_1.json").write_text(json.dumps({"headRefOid": "sha1", "labels": []}))
    calls, _ = _run(tmp_path, [_declared()], timelines={1: _declaration()})
    assert calls == []


@pytest.mark.parametrize("hold", ["automerge-hold", "no-auto-merge", "governance-sensitive", "operator-armed"])
def test_a_hold_added_during_the_tick_stops_the_promotion(tmp_path: Path, hold: str) -> None:
    d = tmp_path / "gh"
    d.mkdir()
    (d / "live_1.json").write_text(json.dumps({"headRefOid": "sha1", "labels": [{"name": READY}, {"name": hold}]}))
    calls, out = _run(tmp_path, [_declared()], timelines={1: _declaration()})
    assert calls == []
    assert f"was labelled {hold} since this tick began" in out


def test_a_promotion_that_stopped_after_marking_ready_is_finished(tmp_path: Path) -> None:
    calls, _ = _run(tmp_path, [_declared()], timelines={1: _declaration()}, fail=("--add-label approved-to-merge",))
    assert calls == PROMOTE[:2]  # the label call was attempted and refused
    calls, _ = _run(tmp_path, [_declared(draft=False)], timelines={1: _declaration()})
    assert calls == PROMOTE[1:]


def test_a_dry_run_promotes_nothing(tmp_path: Path) -> None:
    calls, out = _run(tmp_path, [_declared()], timelines={1: _declaration()}, PR_QUEUE_DRY_RUN="1")
    assert calls == []
    assert "dry-run: gh pr ready 1" in out
    assert _state(tmp_path, ".declared") == ""


# --- explicit holds ---------------------------------------------------------------


@pytest.mark.parametrize("hold", ["automerge-hold", "no-auto-merge"])
def test_a_held_pr_is_not_armed_and_the_queue_moves_on(tmp_path: Path, hold: str) -> None:
    calls, out = _run(
        tmp_path,
        [_pr(1, labels=(LABEL, hold)), _pr(2)],
        timelines={1: _timeline(labelled_min_ago=10), 2: _timeline(labelled_min_ago=5)},
    )
    assert calls == [_arm(2)]
    assert f"#1 is labelled {hold}, an explicit hold" in out


def test_a_hold_disarms_the_queues_own_arm_and_keeps_the_approval(tmp_path: Path) -> None:
    calls, out = _run(tmp_path, [_pr(1, labels=(LABEL, "automerge-hold"), armed_min_ago=5)], arms={1: 5})
    assert calls == ["pr merge 1 -R o/r --disable-auto"]
    assert "an explicit hold" in out
    assert not any("--remove-label" in call for call in calls)


def test_a_hold_added_during_the_tick_is_seen_before_arming(tmp_path: Path) -> None:
    d = tmp_path / "gh"
    d.mkdir()
    (d / "prs_live.json").write_text(json.dumps([_pr(1, labels=(LABEL, "automerge-hold"))]))
    calls, out = _run(tmp_path, [_pr(1)])
    (d / "prs_live.json").unlink()
    assert calls == []
    assert "since this tick began; not armed" in out


def test_a_declared_draft_missing_a_review_family_gets_its_review_requested(tmp_path: Path) -> None:
    calls, _ = _run(tmp_path, [_declared(labels=(READY,), review="ACTION_REQUIRED")], timelines={1: _declaration()})
    assert calls == [f"pr edit 1 -R o/r --add-label {REQUESTED}"]
    for labels in ((READY, REQUESTED), (READY, "no-auto-review")):
        calls, _ = _run(tmp_path, [_declared(labels=labels, review="ACTION_REQUIRED")], timelines={1: _declaration()})
        assert calls == [], labels


# --- delegated landing of governance-sensitive PRs (operator rulings, 2026-11-16/29) ---
# The queue may land a sensitive PR after two-family review.
# The 2026-11-16 `Expected effect:` line and 24-hour veto window were dropped
# on 2026-11-29; PR_QUEUE_REQUIRE_EFFECT and PR_QUEUE_VETO_WINDOW_MIN restore
# them, and the tests of those rules set them.


EFFECT = "Expected effect: pause rate unchanged; guide verdicts rise slightly near the risk line."
SENSITIVE = _files(("config/governance_config.py", "modified", "b1",
                    "@@ -1 +1 @@\n-RISK_APPROVE_THRESHOLD = 0.3\n+RISK_APPROVE_THRESHOLD = 0.4"))
DAY = 24 * 60
WINDOW = {"PR_QUEUE_VETO_WINDOW_MIN": str(DAY)}
EFFECT_RULE = {"PR_QUEUE_REQUIRE_EFFECT": "1"}
AGENT_LANDS = "an agent lands it directly once CI is green and two model families"
RESERVED = (
    "scripts/dev/governance_sensitivity_manifest.tsv",
    "scripts/dev/check_governance_sensitivity.sh",
    ".github/workflows/governance-sensitivity.yml",
)


def _delegable(tmp_path: Path, n: int = 1, *, labelled_min_ago: float = DAY + 60, head: str = "aaa",
               policy: bool = True, **kw) -> tuple[dict, list]:
    """A sensitive PR whose approval was pinned when the label went on."""
    _manifest(tmp_path, "config/governance_config.py\tRISK_APPROVE_THRESHOLD\tthe risk line")
    if policy:
        _review_policy(tmp_path, "config/governance_config.py")
    kw.setdefault("body", EFFECT)
    timeline = _timeline(labelled_min_ago, labelled_min_ago + 30)
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    with (state / "approvals").open("a") as handle:
        handle.write(f"{n} {head} {timeline[-1]['created_at']} fp\n")
    return _pr(n, head=head, **kw), timeline


@pytest.mark.parametrize("body", [
    "Expected effect: Narrowing the risk band lowers the pause rate by a small amount.",
    "Expected effect: NaN handling only; pause and verdict rates are unchanged.",
    "Expected effect: Unknowns in the outcome term now read as held, so fewer guide verdicts.",
    "Expected effect: Filling the missing axis stops spurious pauses for new agents.",
])
def test_an_effect_that_merely_starts_like_a_placeholder_is_accepted(tmp_path: Path, body: str) -> None:
    pr, timeline = _delegable(tmp_path, body=body)
    calls, _ = _run(tmp_path, [pr], timelines={1: timeline}, compares={"aaa": SENSITIVE},
                    PR_QUEUE_REQUIRED_CHECKS="", **EFFECT_RULE)
    assert calls == [_arm(1, "aaa")]


@pytest.mark.parametrize("body", [
    "Expected effect: unknown at this time, to be measured",
    "Expected effect: N/A - this is a refactor only change",
    "Expected effect: fill in before merging this change",
    "Expected effect: TODO: describe the pause-rate effect",
])
def test_a_placeholder_followed_by_more_words_is_still_a_placeholder(tmp_path: Path, body: str) -> None:
    pr, timeline = _delegable(tmp_path, body=body)
    calls, out = _run(tmp_path, [pr], timelines={1: timeline}, compares={"aaa": SENSITIVE},
                      PR_QUEUE_REQUIRED_CHECKS="", **EFFECT_RULE)
    assert calls == [] and "its body has no Expected effect: line" in out


def test_a_sensitive_pr_is_armed_after_the_veto_window(tmp_path: Path) -> None:
    pr, timeline = _delegable(tmp_path)
    calls, _ = _run(tmp_path, [pr], timelines={1: timeline}, compares={"aaa": SENSITIVE},
                    PR_QUEUE_REQUIRED_CHECKS="", **WINDOW, **EFFECT_RULE)
    assert calls == [_arm(1, "aaa")]


@pytest.mark.parametrize("window", [None, "0"])
def test_by_default_a_sensitive_pr_is_armed_without_a_veto_window(tmp_path: Path, window: str | None) -> None:
    # Operator ruling 2026-11-29: agents land these after green CI and
    # two-family review. Labelled five minutes ago, it arms on this tick.
    pr, timeline = _delegable(tmp_path, labelled_min_ago=5)
    env = {} if window is None else {"PR_QUEUE_VETO_WINDOW_MIN": window}
    calls, out = _run(tmp_path, [pr], timelines={1: timeline}, compares={"aaa": SENSITIVE},
                      PR_QUEUE_REQUIRED_CHECKS="", PR_QUEUE_NOTIFY="1", **env)
    assert calls == [_arm(1, "aaa")]
    assert "veto window" not in out


def test_a_window_notice_without_an_effect_line_names_no_effect(tmp_path: Path) -> None:
    pr, timeline = _delegable(tmp_path, labelled_min_ago=60, body="No effect line here.")
    calls, _ = _run(tmp_path, [pr], timelines={1: timeline}, compares={"aaa": SENSITIVE},
                    PR_QUEUE_REQUIRED_CHECKS="", PR_QUEUE_NOTIFY="1", **WINDOW)
    notices = _notices(calls)
    assert len(notices) == 1 and "veto window open" in notices[0]
    assert "Stated effect" not in notices[0]


def test_by_default_a_sensitive_pr_needs_no_effect_line(tmp_path: Path) -> None:
    pr, timeline = _delegable(tmp_path, labelled_min_ago=5, body="No effect line here.")
    calls, _ = _run(tmp_path, [pr], timelines={1: timeline}, compares={"aaa": SENSITIVE},
                    PR_QUEUE_REQUIRED_CHECKS="")
    assert calls == [_arm(1, "aaa")]
    calls, out = _run(tmp_path, [pr], timelines={1: timeline}, compares={"aaa": SENSITIVE},
                      PR_QUEUE_REQUIRED_CHECKS="", **EFFECT_RULE)
    assert calls == [] and "its body has no Expected effect: line" in out


@pytest.mark.parametrize("value", ["2", "yes"])
def test_a_malformed_effect_rule_fails_the_tick_without_acting(tmp_path: Path, value: str) -> None:
    pr, timeline = _delegable(tmp_path)
    calls, out = _run(tmp_path, [pr], timelines={1: timeline}, compares={"aaa": SENSITIVE},
                      PR_QUEUE_REQUIRED_CHECKS="", PR_QUEUE_REQUIRE_EFFECT=value, expect_rc=1)
    assert calls == [] and "PR_QUEUE_REQUIRE_EFFECT must be 0 or 1" in out


@pytest.mark.parametrize("window", ["1d", "-5", "1.5", "1000000", "999999999999999999999999", "060", "01440"])
def test_a_malformed_veto_window_fails_the_tick_without_acting(tmp_path: Path, window: str) -> None:
    pr, timeline = _delegable(tmp_path)
    calls, out = _run(tmp_path, [pr], timelines={1: timeline}, compares={"aaa": SENSITIVE},
                      PR_QUEUE_REQUIRED_CHECKS="", PR_QUEUE_VETO_WINDOW_MIN=window, expect_rc=1)
    assert calls == []
    assert "PR_QUEUE_VETO_WINDOW_MIN must be a whole number of minutes" in out


def test_a_sensitive_pr_is_not_armed_inside_the_veto_window(tmp_path: Path) -> None:
    pr, timeline = _delegable(tmp_path, labelled_min_ago=DAY - 30)
    calls, out = _run(tmp_path, [pr], timelines={1: timeline}, compares={"aaa": SENSITIVE},
                      PR_QUEUE_REQUIRED_CHECKS="", PR_QUEUE_NOTIFY="1", **WINDOW)
    notices = _notices(calls)
    assert calls == notices and len(notices) == 1
    assert "veto window open" in notices[0] and f"Removing `{LABEL}`" in notices[0]
    ends = datetime.strptime(timeline[-1]["created_at"], "%Y-%m-%dT%H:%M:%SZ") + timedelta(hours=24)
    assert ends.strftime("%Y-%m-%dT%H:%M:%SZ") in notices[0]
    assert "pause rate unchanged" in notices[0]
    assert "its veto window is open until" in out


def test_a_renewed_label_restarts_the_veto_window(tmp_path: Path) -> None:
    # Labelled two days ago, then removed and re-added an hour ago.
    pr, timeline = _delegable(tmp_path, labelled_min_ago=60)
    timeline.insert(0, {"event": "labeled", "label": {"name": LABEL}, "created_at": _iso(2 * DAY)})
    calls, out = _run(tmp_path, [pr], timelines={1: timeline}, compares={"aaa": SENSITIVE},
                      PR_QUEUE_REQUIRED_CHECKS="", **WINDOW)
    assert calls == []
    assert "its veto window is open until" in out


def test_a_waiting_sensitive_pr_does_not_hold_the_slot(tmp_path: Path) -> None:
    pr, timeline = _delegable(tmp_path, labelled_min_ago=60)
    calls, _ = _run(tmp_path, [pr, _pr(2, head="bbb")], timelines={1: timeline, 2: _timeline(8)},
                    compares={"aaa": SENSITIVE, "bbb": PLAIN}, PR_QUEUE_REQUIRED_CHECKS="", **WINDOW)
    assert calls == [_arm(2, "bbb")]


@pytest.mark.parametrize(
    "body",
    [
        "",
        "Expected effect:",
        "Expected effect: TBD",
        "Expected effect: none",
        "Expected effect: <state the effect on pause and verdict rates>",
        "The Expected effect: pause rate unchanged, verdicts unchanged, as measured.",
    ],
)
def test_a_sensitive_pr_without_a_stated_effect_is_not_armed(tmp_path: Path, body: str) -> None:
    pr, timeline = _delegable(tmp_path, body=body)
    calls, out = _run(tmp_path, [pr, _pr(2, head="bbb")], timelines={1: timeline, 2: _timeline(8)},
                      compares={"aaa": SENSITIVE, "bbb": PLAIN}, PR_QUEUE_REQUIRED_CHECKS="", PR_QUEUE_NOTIFY="1",
                      **EFFECT_RULE)
    notices = _notices(calls)
    assert len(notices) == 1 and "no `Expected effect:` line" in notices[0]
    assert [c for c in calls if c not in notices] == [_arm(2, "bbb")]
    assert "its body has no Expected effect: line" in out


@pytest.mark.parametrize("review", ["NEUTRAL", "ACTION_REQUIRED", "FAILURE", None])
def test_a_sensitive_pr_is_not_armed_until_review_passes(tmp_path: Path, review: str | None) -> None:
    pr, timeline = _delegable(tmp_path, review=review)
    calls, out = _run(tmp_path, [pr], timelines={1: timeline}, compares={"aaa": SENSITIVE},
                      PR_QUEUE_REQUIRED_CHECKS="")
    assert not [c for c in calls if "--auto" in c]
    if review == "NEUTRAL":
        assert calls == ["pr edit 1 -R o/r --add-label review-requested"]
        assert "review=NEUTRAL" in out
    elif review is None:
        assert calls == []
        assert "review=MISSING" in out


def test_a_sensitive_diff_outside_two_family_review_stays_hand_merge(tmp_path: Path) -> None:
    # Nothing in the diff is on second_family_paths, so a passing `review`
    # would not show two model families.
    pr, timeline = _delegable(tmp_path, policy=False)
    calls, out = _run(tmp_path, [pr, _pr(2, head="bbb")], timelines={1: timeline, 2: _timeline(8)},
                      compares={"aaa": SENSITIVE, "bbb": PLAIN}, PR_QUEUE_REQUIRED_CHECKS="", PR_QUEUE_NOTIFY="1")
    notices = _notices(calls)
    assert len(notices) == 1 and "two-family review" in notices[0] and AGENT_LANDS in notices[0]
    assert [c for c in calls if c not in notices] == [_arm(2, "bbb")]
    assert "outside two-family review" in out


@pytest.mark.parametrize("policy", ["", "missing"])
def test_delegation_fails_closed_without_a_readable_review_policy(tmp_path: Path, policy: str) -> None:
    pr, timeline = _delegable(tmp_path)
    calls, _ = _run(tmp_path, [pr], timelines={1: timeline}, compares={"aaa": SENSITIVE},
                    PR_QUEUE_REQUIRED_CHECKS="",
                    PR_QUEUE_REVIEW_POLICY=policy and str(tmp_path / "gone.json"))
    assert calls == []


@pytest.mark.parametrize("path", RESERVED)
@pytest.mark.parametrize("listed", [True, False])
def test_the_manifest_its_checker_and_its_workflow_stay_hand_merge(tmp_path: Path, path: str, listed: bool) -> None:
    # Whatever else holds: reviewed, effect stated, window long past, and
    # whether or not the base's manifest still lists the file.
    pr, timeline = _delegable(tmp_path)
    if listed:
        _manifest(tmp_path, f"{path}\t-\tthe advisory's own wiring")
    _review_policy(tmp_path, path, "config/governance_config.py")
    diff = _files((path, "modified", "b7", "@@ -1 +1 @@\n-a\n+b"))
    calls, out = _run(tmp_path, [pr, _pr(2, head="bbb")], timelines={1: timeline, 2: _timeline(8)},
                      compares={"aaa": diff, "bbb": PLAIN}, PR_QUEUE_REQUIRED_CHECKS="", PR_QUEUE_NOTIFY="1")
    notices = _notices(calls)
    assert len(notices) == 1 and "never arms" in notices[0] and AGENT_LANDS in notices[0] and path in notices[0]
    assert [c for c in calls if c not in notices] == [_arm(2, "bbb")]
    assert f"#1 touches {path}, which the queue never arms" in out


def test_a_rename_out_of_a_hand_merge_file_still_counts(tmp_path: Path) -> None:
    pr, timeline = _delegable(tmp_path)
    moved = {"files": [{"filename": "scripts/dev/elsewhere.sh", "previous_filename": RESERVED[1],
                        "status": "renamed", "sha": "b3", "patch": "@@ -1 +1 @@\n-a\n+b"}]}
    calls, out = _run(tmp_path, [pr], timelines={1: timeline}, compares={"aaa": moved}, PR_QUEUE_REQUIRED_CHECKS="")
    assert calls == []
    assert "which the queue never arms" in out


@pytest.mark.parametrize("broken", ["manifest", "diff", "truncated", "no-patch", "timeline"])
def test_delegation_fails_closed(tmp_path: Path, broken: str) -> None:
    pr, timeline = _delegable(tmp_path)
    env: dict = {"PR_QUEUE_REQUIRED_CHECKS": ""}
    kw: dict = {"compares": {"aaa": SENSITIVE}}
    if broken == "manifest":
        env["PR_QUEUE_SENSITIVITY_MANIFEST"] = str(tmp_path / "gone.tsv")
    elif broken == "diff":
        kw["compares"] = {"aaa": None}
    elif broken == "truncated":
        many = [(f"docs/{i}.md", "modified", f"b{i}", "+x") for i in range(299)]
        kw["compares"] = {"aaa": _files(*many, *[tuple(SENSITIVE["files"][0].values())])}
    elif broken == "no-patch":
        # A second manifest row matches first; the unreadable one still decides.
        _manifest(tmp_path, "tests/test_outcome_corroboration.py\t-\tanti-gaming",
                  "config/governance_config.py\tRISK_APPROVE_THRESHOLD\tthe risk line")
        kw["compares"] = {"aaa": _files(("tests/test_outcome_corroboration.py", "modified", "b0", "+x"),
                                        ("config/governance_config.py", "modified", "b1", None))}
    else:
        kw["timeline_fails"] = (1,)
    calls, _ = _run(tmp_path, [pr], timelines={1: timeline}, **kw, **env)
    assert calls == []


def test_the_old_rule_is_one_setting_away(tmp_path: Path) -> None:
    pr, timeline = _delegable(tmp_path)
    calls, out = _run(tmp_path, [pr, _pr(2, head="bbb")], timelines={1: timeline, 2: _timeline(8)},
                      compares={"aaa": SENSITIVE, "bbb": PLAIN}, PR_QUEUE_REQUIRED_CHECKS="",
                      PR_QUEUE_SENSITIVE_DELEGATED="0", PR_QUEUE_NOTIFY="1")
    notices = _notices(calls)
    assert len(notices) == 1 and "operator merges it by hand" in notices[0]
    assert [c for c in calls if c not in notices] == [_arm(2, "bbb")]
    assert "the operator merges it by hand; skipped" in out


def test_the_old_rule_still_reads_the_label(tmp_path: Path) -> None:
    pr, timeline = _delegable(tmp_path, labels=(LABEL, "governance-sensitive"))
    calls, out = _run(tmp_path, [pr], timelines={1: timeline}, compares={"aaa": PLAIN},
                      PR_QUEUE_REQUIRED_CHECKS="", PR_QUEUE_SENSITIVE_DELEGATED="0")
    assert calls == []
    assert "#1 is labelled governance-sensitive; the operator merges it by hand" in out


def test_the_label_alone_makes_a_pr_wait_out_the_window(tmp_path: Path) -> None:
    # CI's label on a diff the manifest no longer matches is still judged as
    # sensitive: it needs the same three conditions.
    _review_policy(tmp_path, "docs/*")
    for sub, age, expected in (("early", 60, []), ("late", DAY + 60, [_arm(1, "aaa")])):
        d = tmp_path / sub
        d.mkdir()
        pr, timeline = _delegable(d, labelled_min_ago=age, labels=(LABEL, "governance-sensitive"), policy=False)
        _review_policy(d, "docs/*")
        calls, _ = _run(d, [pr], timelines={1: timeline}, compares={"aaa": PLAIN}, PR_QUEUE_REQUIRED_CHECKS="",
                        **WINDOW)
        assert calls == expected, sub


def test_a_veto_during_the_tick_stops_the_arming(tmp_path: Path) -> None:
    pr, timeline = _delegable(tmp_path)
    d = tmp_path / "gh"
    d.mkdir()
    (d / "prs_live.json").write_text(json.dumps([_pr(1, head="aaa", labels=(), body=EFFECT)]))
    calls, out = _run(tmp_path, [pr], timelines={1: timeline}, compares={"aaa": SENSITIVE},
                      PR_QUEUE_REQUIRED_CHECKS="")
    assert calls == []
    assert f"#1 lost {LABEL} since this tick began (a veto); not armed" in out


def test_a_label_renewed_during_the_tick_restarts_the_window(tmp_path: Path) -> None:
    # Removed and re-added after the tick read the label time: the label is
    # present in the live re-read, but its 24 hours have only just begun.
    pr, timeline = _delegable(tmp_path)
    d = tmp_path / "gh"
    d.mkdir()
    (d / "prs_live.json").write_text(json.dumps([pr]))
    (d / "timeline_1_later.json").write_text(json.dumps(_timeline(1, DAY + 90)))
    calls, out = _run(tmp_path, [pr], timelines={1: timeline}, compares={"aaa": SENSITIVE},
                      PR_QUEUE_REQUIRED_CHECKS="")
    assert calls == []
    assert "its veto window restarts; not armed" in out


def test_an_unreadable_label_time_at_arming_fails_closed(tmp_path: Path) -> None:
    pr, timeline = _delegable(tmp_path)
    d = tmp_path / "gh"
    d.mkdir()
    (d / "prs_live.json").write_text(json.dumps([pr]))
    (d / "timeline_1_later.json").write_text("[]")
    calls, out = _run(tmp_path, [pr], timelines={1: timeline}, compares={"aaa": SENSITIVE},
                      PR_QUEUE_REQUIRED_CHECKS="")
    assert calls == []
    assert "its veto window restarts; not armed" in out


@pytest.mark.parametrize("review", [None, "PENDING"])
def test_a_sensitive_pr_whose_review_is_still_being_evaluated_keeps_its_place(tmp_path: Path, review: str | None) -> None:
    # Past its window, review not yet reported on this head (the usual state
    # just after the queue updated its branch). It waits like any PR: letting
    # #2 land first would move the base and send #1 round the update loop.
    pr, timeline = _delegable(tmp_path, review=review)
    calls, out = _run(tmp_path, [pr, _pr(2, head="bbb")], timelines={1: timeline, 2: _timeline(8)},
                      compares={"aaa": SENSITIVE, "bbb": PLAIN}, PR_QUEUE_REQUIRED_CHECKS="")
    assert calls == []
    assert f"#1 waiting on review={review or 'MISSING'}" in out


def test_a_skipped_or_running_review_run_does_not_hide_or_fake_a_waiver(tmp_path: Path) -> None:
    waived = "second family waived by the operator (2 changed line(s) on config/governance_config.py; have: openai): tiny"
    for sub_dir, runs, expected in (
        # A later skipped run (the workflow also fires on `labeled`) must not mask the waiver.
        ("skipped", [{"name": "review", "status": "completed", "conclusion": "success",
                      "started_at": "2026-01-01T00:00:00Z", "completed_at": "2026-01-01T00:01:00Z",
                      "output": {"title": waived}},
                     {"name": "review", "status": "completed", "conclusion": "skipped",
                      "started_at": "2026-01-02T00:00:00Z", "completed_at": "2026-01-02T00:00:01Z",
                      "output": {"title": None}}], []),
        # A superseded waived run under a newer two-family pass is not a waiver.
        ("superseded", [{"name": "review", "status": "completed", "conclusion": "success",
                         "started_at": "2026-01-01T00:00:00Z", "completed_at": "2026-01-01T00:01:00Z",
                         "output": {"title": waived}},
                        {"name": "review", "status": "completed", "conclusion": "success",
                         "started_at": "2026-01-02T00:00:00Z", "completed_at": "2026-01-02T00:01:00Z",
                         "output": {"title": "clean (codex, antigravity)"}}], [_arm(1, "aaa")]),
    ):
        d = tmp_path / sub_dir
        d.mkdir()
        pr, timeline = _delegable(d)
        (d / "gh").mkdir()
        (d / "gh" / "checkruns_aaa.json").write_text(json.dumps({"check_runs": runs}))
        calls, _ = _run(d, [pr], timelines={1: timeline}, compares={"aaa": SENSITIVE}, PR_QUEUE_REQUIRED_CHECKS="")
        assert calls == expected, sub_dir


def _review_title(tmp_path: Path, title: str | None, sha: str = "aaa") -> None:
    d = tmp_path / "gh"
    d.mkdir(exist_ok=True)
    if title is None:
        (d / f"checkruns_{sha}.fail").write_text("")
    else:
        (d / f"checkruns_{sha}.json").write_text(json.dumps({"check_runs": [
            {"name": "review", "completed_at": "2026-01-01T00:00:00Z", "output": {"title": "clean (codex)"}},
            {"name": "review", "completed_at": "2026-01-02T00:00:00Z", "output": {"title": title}}]}))


@pytest.mark.parametrize("title, why", [
    ("second family waived by the operator (2 changed line(s) on config/governance_config.py; have: openai): tiny",
     "its review passed on an operator waiver, not on two model families"),
    (None, "its review check could not be read"),
])
def test_a_review_that_passed_on_a_waiver_is_not_two_families(tmp_path: Path, title, why) -> None:
    # `review` is green either way; only its title says one family was waived.
    pr, timeline = _delegable(tmp_path)
    _review_title(tmp_path, title)
    calls, out = _run(tmp_path, [pr, _pr(2, head="bbb")], timelines={1: timeline, 2: _timeline(8)},
                      compares={"aaa": SENSITIVE, "bbb": PLAIN}, PR_QUEUE_REQUIRED_CHECKS="")
    assert calls == [_arm(2, "bbb")]
    assert why in out and "waiting for two reviewing families" in out


WAIVED = "second family waived by the operator (2 changed line(s) on config/governance_config.py; have: openai): tiny"


def _tagged_run(pr: int, title: str, day: int, head: str = "aaa", conclusion: str = "success",
                status: str = "completed") -> dict:
    return {"name": "review", "status": status, "conclusion": conclusion,
            "external_id": f"unitares-review:{pr}:{head}",
            "started_at": f"2026-01-0{day}T00:00:00Z", "completed_at": f"2026-01-0{day}T00:01:00Z",
            "output": {"title": title}}


@pytest.mark.parametrize("runs, armed, why, rollup", [
    # Another open PR on the same head passed later; its run is not this PR's.
    ([_tagged_run(1, WAIVED, 1), _tagged_run(2, "clean (codex, antigravity)", 2)], False,
     "its review passed on an operator waiver, not on two model families", "SUCCESS"),
    # Only the other PR has reported on this head: this PR's review is MISSING,
    # and the queue waits for it rather than handing the PR to the operator.
    ([_tagged_run(2, "clean (codex, antigravity)", 2)], False, "waiting on review=MISSING", "SUCCESS"),
    # An untagged pass on a head that also carries tagged runs cannot be
    # attributed to this PR, so it does not stand in for this PR's review.
    ([{"name": "review", "status": "completed", "conclusion": "success",
       "started_at": "2026-01-01T00:00:00Z", "completed_at": "2026-01-01T00:01:00Z",
       "output": {"title": "clean (codex, antigravity)"}},
      _tagged_run(2, "clean (codex, antigravity)", 2)], False, "waiting on review=MISSING", "SUCCESS"),
    # A skipped run from a `labeled` workflow is not this PR's review either.
    ([_tagged_run(2, "clean (codex, antigravity)", 2),
      {"name": "review", "status": "completed", "conclusion": "skipped",
       "started_at": "2026-01-03T00:00:00Z", "completed_at": "2026-01-03T00:00:01Z",
       "output": {"title": None}}], False, "waiting on review=MISSING", "SUCCESS"),
    # This PR's own two-family pass still lands it, whatever the other PR's run says.
    ([_tagged_run(1, "clean (codex, antigravity)", 1), _tagged_run(2, WAIVED, 2)], True, None, "SUCCESS"),
    # This PR's review needs action; a newer pass on the other PR does not hide it.
    ([_tagged_run(1, "FINDINGS(1)", 1, conclusion="action_required"),
      _tagged_run(2, "clean (codex, antigravity)", 2)], False, "ACTION_REQUIRED", "SUCCESS"),
    # This PR's review is still running.
    ([_tagged_run(1, "", 1, conclusion=None, status="in_progress"),
      _tagged_run(2, "clean (codex, antigravity)", 2)], False, "review=PENDING", "SUCCESS"),
    # This PR passed; the other PR's newer unreviewed or findings run, which
    # is what the head's rollup shows, does not hold it back.
    ([_tagged_run(1, "clean (codex, antigravity)", 1),
      _tagged_run(2, "unreviewed", 2, conclusion="neutral")], True, None, "NEUTRAL"),
    ([_tagged_run(1, "clean (codex, antigravity)", 1),
      _tagged_run(2, "FINDINGS(1)", 2, conclusion="action_required")], True, None, "ACTION_REQUIRED"),
])
def test_review_runs_are_read_for_this_pr_not_for_its_head(tmp_path: Path, runs, armed, why, rollup) -> None:
    pr, timeline = _delegable(tmp_path, review=rollup)
    (tmp_path / "gh").mkdir()
    (tmp_path / "gh" / "checkruns_aaa.json").write_text(json.dumps({"check_runs": runs}))
    calls, out = _run(tmp_path, [pr], timelines={1: timeline}, compares={"aaa": SENSITIVE},
                      PR_QUEUE_REQUIRED_CHECKS="")
    expected = [_arm(1, "aaa")] if armed else (
        ["pr edit 1 -R o/r --add-label review-requested"] if why == "ACTION_REQUIRED" else []
    )
    assert calls == expected
    if why:
        assert why in out
    if why and "MISSING" in why:
        assert "waiting for two reviewing families" not in out


def test_unreadable_review_runs_leave_the_rollup_as_reported(tmp_path: Path) -> None:
    # Findings on the head stay parked when the per-PR lookup fails; they are
    # not replaced by a pending entry the default queue does not block on.
    (tmp_path / "gh").mkdir()
    (tmp_path / "gh" / "checkruns_aaa.fail").write_text("")
    calls, out = _run(tmp_path, [_pr(1, head="aaa", review="ACTION_REQUIRED")])
    assert calls == []
    assert "#1 review runs on aaa could not be read" in out
    assert "ACTION_REQUIRED" in out


@pytest.mark.parametrize("required", ["", "review"])
def test_unreadable_review_runs_keep_older_findings_under_a_newer_pass(tmp_path: Path, required) -> None:
    # On a shared head the rollup holds this PR's older findings and the other
    # PR's newer pass; with the lookup failing, the findings still decide.
    (tmp_path / "gh").mkdir()
    (tmp_path / "gh" / "checkruns_aaa.fail").write_text("")
    checks = [_check("test"), _check("review", "ACTION_REQUIRED", run=900, started_min_ago=60),
              _check("review", "SUCCESS", run=901, started_min_ago=5)]
    calls, out = _run(tmp_path, [_pr(1, head="aaa", checks=checks, review=None)],
                      PR_QUEUE_REQUIRED_CHECKS=required)
    assert calls == []
    assert "ACTION_REQUIRED" in out
    assert "waiting on" not in out


def test_unreadable_review_runs_never_lend_another_prs_pass(tmp_path: Path) -> None:
    # The head's newest pass may be another PR's; where review is required, a
    # failed lookup makes this PR wait instead of arming on it.
    (tmp_path / "gh").mkdir()
    (tmp_path / "gh" / "checkruns_aaa.fail").write_text("")
    calls, out = _run(tmp_path, [_pr(1, head="aaa", review="SUCCESS")], PR_QUEUE_REQUIRED_CHECKS="review")
    assert calls == []
    assert "review=PENDING" in out


def test_an_effect_line_removed_since_the_snapshot_stops_the_arm(tmp_path: Path) -> None:
    pr, timeline = _delegable(tmp_path)
    (tmp_path / "gh").mkdir()
    (tmp_path / "gh" / "prs_live.json").write_text(json.dumps([{**pr, "body": "No stated effect any more."}]))
    calls, out = _run(tmp_path, [pr], timelines={1: timeline}, compares={"aaa": SENSITIVE},
                      PR_QUEUE_REQUIRED_CHECKS="", **EFFECT_RULE)
    assert calls == []
    assert "#1 lost its Expected effect: line since this tick began; not armed" in out


def test_the_waiver_wording_the_queue_looks_for_is_the_gates(tmp_path: Path) -> None:
    gate = (Path(__file__).resolve().parents[1] / "scripts" / "dev" / "review_gate.py").read_text()
    assert 'return ("success", f"second family waived by the operator (' in gate


def test_a_delegated_arm_that_still_meets_its_conditions_is_left_armed(tmp_path: Path) -> None:
    pr, timeline = _delegable(tmp_path, n=3, armed_min_ago=20)
    calls, _ = _run(tmp_path, [pr, _pr(4, head="ddd")], timelines={3: timeline, 4: _timeline(8)},
                    compares={"aaa": SENSITIVE, "ddd": PLAIN}, arms={3: 20}, PR_QUEUE_REQUIRED_CHECKS="")
    assert calls == []  # it holds the slot


@pytest.mark.parametrize("lost", ["review", "effect", "window", "timeline", "reserved"])
def test_a_delegated_arm_that_loses_a_condition_is_disarmed(tmp_path: Path, lost: str) -> None:
    kw: dict = {}
    run_kw: dict = {"compares": {"aaa": SENSITIVE}}
    if lost == "review":
        kw["review"] = "NEUTRAL"
    elif lost == "effect":
        kw["body"] = "The effect line was edited away."
        run_kw.update(EFFECT_RULE)
    elif lost == "window":
        kw["labelled_min_ago"] = 60  # re-labelled since it was armed
        run_kw.update(WINDOW)
    elif lost == "timeline":
        run_kw["timeline_fails"] = (3,)
    else:
        run_kw["compares"] = {"aaa": _files(*[tuple(SENSITIVE["files"][0].values())],
                                            (RESERVED[0], "modified", "b9", "+x"))}
    pr, timeline = _delegable(tmp_path, n=3, armed_min_ago=20, **kw)
    calls, out = _run(tmp_path, [pr], timelines={3: timeline}, arms={3: 20}, PR_QUEUE_REQUIRED_CHECKS="", **run_kw)
    assert calls == ["pr merge 3 -R o/r --disable-auto"]
    assert "#3 armed but" in out


def test_a_declared_draft_on_a_sensitive_diff_is_not_promoted_under_delegation(tmp_path: Path) -> None:
    # Delegation covers a PR its owner marked ready and labelled, not an
    # advance declaration.
    _manifest(tmp_path, "config/governance_config.py\tRISK_APPROVE_THRESHOLD\tthe risk line")
    _review_policy(tmp_path, "config/governance_config.py")
    calls, out = _run(tmp_path, [_declared(head="aaa", body=f"{FIX}\n\n{EFFECT}")],
                      timelines={1: _declaration(declared_min_ago=DAY + 60, pushed_min_ago=DAY + 90)},
                      compares={"aaa": SENSITIVE})
    assert calls == []
    assert "declared ready but touches a governance-sensitive surface" in out


def test_every_manifest_file_is_under_two_family_review() -> None:
    # The delegated route needs `review` to mean two model families. That holds
    # only while each manifest path is on second_family_paths, whole-file.
    import fnmatch

    manifest = (REPO / "scripts/dev/governance_sensitivity_manifest.tsv").read_text().splitlines()
    paths = {line.split("\t")[0] for line in manifest if line.strip() and not line.startswith("#")}
    globs = json.loads((REPO / "scripts/dev/review_policy.json").read_text())["second_family_paths"]
    assert set(RESERVED) <= paths
    missing = sorted(p for p in paths if not any(fnmatch.fnmatch(p, g) for g in globs))
    assert missing == [], f"add to scripts/dev/review_policy.json second_family_paths: {missing}"


def test_the_queue_names_the_same_hand_merge_files_as_the_docs() -> None:
    script = SCRIPT.read_text()
    line = next(row for row in script.splitlines() if row.startswith("HAND_MERGE_ONLY_PATHS="))
    assert line.split("=", 1)[1].strip('"').split() == list(RESERVED)
    doc = (REPO / "docs/dev/GOVERNANCE_SENSITIVITY.md").read_text()
    for path in RESERVED:
        assert (REPO / path).exists(), path
        assert f"`{path}`" in doc, path


def test_queued_unreviewed_pr_respects_no_auto_review_and_requests_once(tmp_path: Path) -> None:
    _review_policy(tmp_path, "src/identity/*")
    # Already carries review-requested: do not re-add it.
    pr_req = _unreviewed(1, "aaa")
    pr_req["labels"].append({"name": "review-requested"})
    calls, _ = _run(tmp_path, [pr_req], compares={"aaa": AUTH}, PR_QUEUE_REQUIRED_CHECKS="")
    assert calls == []
    # Carries no-auto-review: never add review-requested.
    pr_hold = _unreviewed(1, "aaa")
    pr_hold["labels"].append({"name": "no-auto-review"})
    calls, _ = _run(tmp_path, [pr_hold], compares={"aaa": AUTH}, PR_QUEUE_REQUIRED_CHECKS="")
    assert calls == []
    # Queued PR with review=ACTION_REQUIRED (e.g. missing second family): requests review once.
    pr_ar = _pr(1, head="aaa", review=None, checks=[_check("test"), _check("review", "ACTION_REQUIRED", run=5)])
    calls, _ = _run(tmp_path, [pr_ar], compares={"aaa": AUTH}, PR_QUEUE_REQUIRED_CHECKS="")
    assert calls == ["pr edit 1 -R o/r --add-label review-requested"]
    # Respects no-auto-review on review=ACTION_REQUIRED too.
    pr_ar_hold = _pr(1, head="aaa", review=None, checks=[_check("test"), _check("review", "ACTION_REQUIRED", run=5)])
    pr_ar_hold["labels"].append({"name": "no-auto-review"})
    calls, _ = _run(tmp_path, [pr_ar_hold], compares={"aaa": AUTH}, PR_QUEUE_REQUIRED_CHECKS="")
    assert calls == []
    # Non-review ACTION_REQUIRED check must NOT add review-requested.
    pr_other_ar = _pr(1, head="aaa", checks=[_check("test"), _check("deploy-approval", "ACTION_REQUIRED", run=5)])
    calls, _ = _run(tmp_path, [pr_other_ar], compares={"aaa": PLAIN}, PR_QUEUE_REQUIRED_CHECKS="")
    assert calls == []


def _read_obs(path: Path) -> tuple[dict, list[dict]]:
    records = [json.loads(line) for line in path.read_text().splitlines() if line.strip()]
    ticks = [r for r in records if r.get("schema") == "unitares.pr_queue_tick.v1"]
    obs = [r for r in records if r.get("schema") == "unitares.pr_queue_observation.v1"]
    assert len(ticks) == 1
    return ticks[0], obs


def test_observations_emitted_with_author_and_substantive_adoption_clock(tmp_path: Path) -> None:
    _review_policy(tmp_path, "src/identity/*")
    obs_file = tmp_path / "obs.jsonl"
    author_uuid = "11111111-2222-3333-4444-555555555555"
    body = (
        "Summary\n\n"
        "```\nModel: fake-quoted-model\nUNITARES agent: 99999999-9999-9999-9999-999999999999\n```\n\n"
        "---\nModel: claude-opus-5-5\nUNITARES agent: 11111111-2222-3333-4444-555555555555\n"
    )
    # PR #1: approved-to-merge, conflicting, last substantive activity 15h ago,
    # with recent babysitter comment + merge-retried label chatter 10m ago
    # (must NOT reset the 12h adoption clock). Touches second_family_paths.
    pr_old = _pr(1, head="aaa", mergeable="CONFLICTING", body=body)
    pr_old["headRefName"] = "claude/auth-fix"
    old_ts = _iso(15 * 60)
    old_timeline = [
        {"event": "committed", "committer": {"name": "a", "date": _iso(16 * 60)}, "message": "work"},
        {"event": "labeled", "label": {"name": LABEL}, "created_at": old_ts},
        {
            "event": "commented",
            "created_at": _iso(10),
            "body": "<!-- pr-queue-notice conflicting aaa -->\n**Merge queue:** skipped",
        },
        {"event": "labeled", "label": {"name": RETRIED}, "created_at": _iso(5)},
        {"event": "labeled", "label": {"name": "review-requested"}, "created_at": _iso(3)},
    ]
    # PR #2: approved-to-merge, conflicting, recent human/agent comment 30m ago
    # -> NOT adoptable yet (needs_owner).
    pr_recent = _pr(2, head="bbb", mergeable="CONFLICTING", body="---\nModel: gpt-6-astra\n")
    pr_recent["headRefName"] = "codex/recent-fix"
    recent_timeline = [
        {"event": "committed", "committer": {"name": "a", "date": _iso(16 * 60)}, "message": "work"},
        {"event": "labeled", "label": {"name": LABEL}, "created_at": old_ts},
        {"event": "commented", "created_at": _iso(30), "body": "Working on the conflict now"},
    ]
    # Pre-pin both labels so step 2 accepts the 15h-old labels.
    state_file = tmp_path / "approvals"
    state_file.write_text(f"1 aaa {old_ts} fpaaa\n2 bbb {old_ts} fpbbb\n")

    _run(
        tmp_path,
        [pr_old, pr_recent],
        timelines={1: old_timeline, 2: recent_timeline},
        compares={"aaa": AUTH, "bbb": PLAIN},
        PR_QUEUE_STATE_FILE=str(state_file),
        PR_QUEUE_OBSERVATIONS_FILE=str(obs_file),
        PR_QUEUE_NOTIFY="0",
    )
    tick, obs = _read_obs(obs_file)
    assert tick["queue_walked"] is True
    assert set(tick["open_prs"]) == {1, 2}
    assert set(tick["evaluated_prs"]) == {1, 2}
    by_pr = {o["pr_number"]: o for o in obs}

    o1 = by_pr[1]
    assert o1["category"] == "adoptable"
    assert o1["adoptable_candidate"] is True
    assert o1["reason_key"] == "conflicting"
    assert o1["head_ref"] == "claude/auth-fix"
    assert o1["author_agent_uuid"] == author_uuid
    assert o1["author_model"] == "claude-opus-5-5"
    assert o1["author_family"] == "anthropic"
    assert o1["second_family_path"] == "src/identity/deep/tokens.py"
    assert o1["last_substantive_activity_at"] == old_ts

    o2 = by_pr[2]
    assert o2["category"] == "needs_owner"
    assert o2["adoptable_candidate"] is False
    assert o2["author_family"] == "openai"
    assert o2["second_family_path"] is None


def test_unqueued_attention_replaces_old_blockers_without_adopting(tmp_path: Path) -> None:
    obs_file = tmp_path / "obs.jsonl"
    quiet = dict(_pr(1, draft=True, labels=(REQUESTED,), body="Model: claude-opus-5-5"),
                 updatedAt=_iso(48 * 60))
    del quiet["statusCheckRollup"]  # fleet omits checks on unqueued heads
    pulls = [
        quiet, _pr(2, labels=(), author="app/dependabot"),
        dict(quiet, number=3, updatedAt=_iso(47 * 60)),
        dict(quiet, number=4, updatedAt="bad"),
        dict(quiet, number=5, isCrossRepository=True),
        dict(quiet, number=6, baseRefName="other"),
        _pr(7, draft=True, labels=()),
        dict(quiet, number=9, baseRefName="other", body="Delivery mode: manual"),
        dict(quiet, number=8, updatedAt=_iso(1), body="Fix\r\nDelivery mode: manual\r\n---"),
    ]
    calls, _ = _run(tmp_path, pulls, PR_QUEUE_OBSERVATIONS_FILE=str(obs_file))
    tick, obs = _read_obs(obs_file)
    assert calls == []
    assert set(tick["evaluated_prs"]) == set(range(1, 10))
    assert {r["pr_number"]: r["reason_key"] for r in obs} == {
        1: "quiet-draft", 2: "unapproved", 8: "manual-draft", 9: "manual-draft",
    }
    assert obs[0]["author_family"] == "anthropic"
    for row in obs:
        assert row["category"] == "needs_owner" and row["stage"] == "unqueued"
        assert row["adoptable_candidate"] is False
        assert row["last_substantive_activity_at"] is None


@pytest.mark.parametrize(
    "body,labels,family",
    [
        ("Model: grok-4.7\nUNITARES agent: 11111111-2222-4333-8444-555555555555\n", (), "xai"),
        ("Model: x-ai/grok-4.7\n", (), "xai"),
        ("Model: glm-5.3\n", (), "zhipu"),
        ("Model: deepseek-v3\n", (), "deepseek"),
        ("Model: muse-spark-1.3\n", (), "meta"),
        ("Model: unavailable\n", ("agent/grok",), "xai"),
        ("Model: o3-mini\n", (), "openai"),
        ("", ("not agent/claude",), "unclassified"),
        ("", (), "unclassified"),
    ],
)
def test_observation_classifies_counted_author_families(
    tmp_path: Path, body: str, labels: tuple[str, ...], family: str
) -> None:
    obs_file = tmp_path / "obs.jsonl"
    pr = dict(_pr(1, draft=True, labels=labels, body=body), updatedAt=_iso(48 * 60))
    pr["headRefName"] = "grok/family-fix"
    del pr["statusCheckRollup"]
    _run(tmp_path, [pr], PR_QUEUE_OBSERVATIONS_FILE=str(obs_file))
    _tick, obs = _read_obs(obs_file)
    assert obs[0]["author_family"] == family
    assert obs[0]["head_ref"] == "grok/family-fix"


def test_observation_falls_back_when_author_family_helper_fails(tmp_path: Path) -> None:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    real_python = shutil.which("python3")
    assert real_python is not None
    wrapper = bindir / "python3"
    wrapper.write_text(
        "#!/usr/bin/env bash\n"
        "for arg in \"$@\"; do\n"
        "  case \"$arg\" in\n"
        "    *queue_author_family.py) exit 1 ;;\n"
        "  esac\n"
        "done\n"
        f'exec "{real_python}" "$@"\n'
    )
    wrapper.chmod(0o755)
    obs_file = tmp_path / "obs.jsonl"
    pr = dict(
        _pr(
            1,
            draft=True,
            labels=("agent/gpt",),
            body="Model: grok-4.7\n",
        ),
        updatedAt=_iso(48 * 60),
    )
    del pr["statusCheckRollup"]
    _run(
        tmp_path,
        [pr],
        PR_QUEUE_OBSERVATIONS_FILE=str(obs_file),
        PATH=f"{bindir}{os.pathsep}{tmp_path / 'gh'}{os.pathsep}{os.environ['PATH']}",
    )
    _tick, obs = _read_obs(obs_file)
    # Helper success would record xai. The previous jq rule maps agent/gpt to openai.
    assert obs[0]["author_family"] == "openai"


def test_unqueued_attention_clears_retargeted_and_operator_prs(tmp_path: Path) -> None:
    obs_file = tmp_path / "obs.jsonl"
    pulls = [
        _pr(1, base="other"),
        _pr(2, base="other", labels=("ready-when-validated",), draft=True, body="Delivery mode: manual"),
        _pr(3, base="other", armed_min_ago=5),
        _pr(4, labels=("operator-armed",)),
        _pr(5, labels=(), draft=True, body="~~~text\nDelivery mode: manual\n~~~"),
        _pr(6, labels=(), draft=True, body="```\nDelivery mode: manual\n```"),
    ]
    fresh = [{"event": "labeled", "label": {"name": "operator-armed"}, "created_at": _iso(2)}]
    calls, out = _run(tmp_path, pulls, timelines={4: fresh}, PR_QUEUE_OBSERVATIONS_FILE=str(obs_file))
    assert calls == []
    assert "holding the slot for the operator" in out
    tick, obs = _read_obs(obs_file)
    assert set(tick["evaluated_prs"]) == set(range(1, 7))
    assert [(r["pr_number"], r["reason_key"]) for r in obs] == [(2, "manual-draft")]


def test_declared_draft_blockers_are_needs_owner_never_adoptable(tmp_path: Path) -> None:
    obs_file = tmp_path / "obs.jsonl"
    old_ts = _iso(24 * 60)
    pr = _declared(
        10,
        head="aaa",
        mergeable="CONFLICTING",
        body="Classification: fix\n\n---\nModel: gemini-4-neon\n",
    )
    pr["headRefName"] = "gemini/draft-fix"
    state_file = tmp_path / "approvals"
    (tmp_path / "approvals.declared").write_text(f"10 aaa {old_ts} fpaaa\n")
    _run(
        tmp_path,
        [pr],
        timelines={10: [{"event": "labeled", "label": {"name": "ready-when-validated"}, "created_at": old_ts}]},
        compares={"aaa": PLAIN},
        PR_QUEUE_STATE_FILE=str(state_file),
        PR_QUEUE_OBSERVATIONS_FILE=str(obs_file),
        PR_QUEUE_NOTIFY="0",
    )
    tick, obs = _read_obs(obs_file)
    assert 10 in tick["evaluated_prs"]
    assert len(obs) == 1
    assert obs[0]["stage"] == "declared"
    assert obs[0]["category"] == "needs_owner"
    assert obs[0]["adoptable_candidate"] is False
    assert obs[0]["reason_key"] == "declared-conflicting"
    assert obs[0]["author_family"] == "google"


def test_opaque_block_emits_automation_broken_and_preserves_exit_2(tmp_path: Path) -> None:
    obs_file = tmp_path / "obs.jsonl"
    pr = _pr(7, head="aaa", armed_min_ago=120, state="BLOCKED", checks=[_check("test")])
    calls, _out = _run(
        tmp_path,
        [pr],
        arms={7: 120},
        compares={"aaa": PLAIN},
        PR_QUEUE_OBSERVATIONS_FILE=str(obs_file),
        PR_QUEUE_NOTIFY="0",
        expect_rc=2,
    )
    assert "pr merge 7 -R o/r --disable-auto" in calls
    tick, obs = _read_obs(obs_file)
    assert 7 in tick["evaluated_prs"]
    assert any(
        o["pr_number"] == 7 and o["category"] == "automation_broken" and o["reason_key"] == "opaque-blocked"
        for o in obs
    )


def test_observations_not_written_on_dry_run_or_unset(tmp_path: Path) -> None:
    obs_file = tmp_path / "obs.jsonl"
    pr = _pr(1, head="aaa", mergeable="CONFLICTING")
    _run(
        tmp_path,
        [pr],
        compares={"aaa": PLAIN},
        PR_QUEUE_DRY_RUN="1",
        PR_QUEUE_OBSERVATIONS_FILE=str(obs_file),
        PR_QUEUE_NOTIFY="0",
    )
    assert not obs_file.exists()
    # Unset PR_QUEUE_OBSERVATIONS_FILE leaves standalone runs unchanged and writes no sidecar.
    calls, _ = _run(
        tmp_path,
        [pr],
        compares={"aaa": PLAIN},
        PR_QUEUE_OBSERVATIONS_FILE="",
        PR_QUEUE_NOTIFY="0",
    )
    assert calls == []
    assert not (tmp_path / "approvals.observations.jsonl").exists()


def test_observations_maps_unreadable_compare_and_counts_owner_activity_events(tmp_path: Path) -> None:
    _review_policy(tmp_path, "src/identity/*")
    obs_file = tmp_path / "obs.jsonl"
    old_ts = _iso(15 * 60)
    state_file = tmp_path / "approvals"
    state_file.write_text(f"1 aaa {old_ts} fpaaa\n2 bbb {old_ts} fpbbb\n3 ccc {old_ts} fpccc\n")

    # PR #1: adoptable, but compare fails when checking second_family_path -> sentinel "unreadable".
    pr_unreadable = _pr(1, head="aaa", mergeable="CONFLICTING")
    # PR #2: owner removed merge-retried 10m ago -> substantive activity, NOT adoptable.
    pr_unlabelled = _pr(2, head="bbb", mergeable="CONFLICTING")
    # PR #3: owner force-pushed 15m ago -> substantive activity, NOT adoptable.
    pr_force = _pr(3, head="ccc", mergeable="CONFLICTING")
    # PR #4: comment created 16h ago but edited 10m ago -> substantive activity, NOT adoptable.
    pr_edited_comment = _pr(4, head="ddd", mergeable="CONFLICTING")
    # PR #5: unpinned (>15m old) with no-auto-merge hold -> MUST stay needs_owner, never adoptable!
    pr_held_unpinned = _pr(5, head="eee", labels=(LABEL, "no-auto-merge"), mergeable="MERGEABLE")
    state_file.write_text(
        f"1 aaa {old_ts} fpaaa\n2 bbb {old_ts} fpbbb\n3 ccc {old_ts} fpccc\n4 ddd {old_ts} fpddd\n"
    )

    timelines = {
        1: [
            {"event": "committed", "committer": {"name": "a", "date": _iso(16 * 60)}, "message": "w"},
            {"event": "labeled", "label": {"name": LABEL}, "created_at": old_ts},
        ],
        2: [
            {"event": "committed", "committer": {"name": "a", "date": _iso(16 * 60)}, "message": "w"},
            {"event": "labeled", "label": {"name": LABEL}, "created_at": old_ts},
            {"event": "unlabeled", "label": {"name": RETRIED}, "created_at": _iso(10)},
        ],
        3: [
            {"event": "committed", "committer": {"name": "a", "date": _iso(16 * 60)}, "message": "w"},
            {"event": "labeled", "label": {"name": LABEL}, "created_at": old_ts},
            {"event": "head_ref_force_pushed", "created_at": _iso(15)},
        ],
        4: [
            {"event": "committed", "committer": {"name": "a", "date": _iso(16 * 60)}, "message": "w"},
            {"event": "labeled", "label": {"name": LABEL}, "created_at": old_ts},
            {"event": "commented", "created_at": _iso(16 * 60), "updated_at": _iso(10), "body": "updated status"},
        ],
        5: [
            {"event": "committed", "committer": {"name": "a", "date": _iso(16 * 60)}, "message": "w"},
            {"event": "labeled", "label": {"name": LABEL}, "created_at": old_ts},
        ],
    }
    _run(
        tmp_path,
        [pr_unreadable, pr_unlabelled, pr_force, pr_edited_comment, pr_held_unpinned],
        timelines=timelines,
        compares={"aaa": None, "bbb": PLAIN, "ccc": PLAIN, "ddd": PLAIN, "eee": PLAIN},
        PR_QUEUE_STATE_FILE=str(state_file),
        PR_QUEUE_OBSERVATIONS_FILE=str(obs_file),
        PR_QUEUE_SENSITIVITY_MANIFEST="",
        PR_QUEUE_SENSITIVE_DELEGATED="0",
        PR_QUEUE_NOTIFY="0",
    )
    _tick, obs = _read_obs(obs_file)
    by_pr = {o["pr_number"]: o for o in obs}
    assert by_pr[1]["category"] == "adoptable"
    assert by_pr[1]["second_family_path"] == "unreadable"
    assert by_pr[2]["category"] == "needs_owner"
    assert by_pr[2]["adoptable_candidate"] is False
    assert by_pr[3]["category"] == "needs_owner"
    assert by_pr[3]["adoptable_candidate"] is False
    assert by_pr[4]["category"] == "needs_owner"
    assert by_pr[4]["adoptable_candidate"] is False
    assert by_pr[5]["category"] == "needs_owner"
    assert by_pr[5]["adoptable_candidate"] is False
    assert by_pr[5]["reason_key"] == "unpinned"


def test_declared_draft_defers_review_request_until_smoke_passes(tmp_path: Path) -> None:
    # A draft whose `smoke` check is still running (using GitHub's GraphQL
    # conclusion=None shape) or not yet reported must not burn a shared-host
    # review slot before fast lint/freshness checks pass.
    pending_smoke = _declared(
        labels=(READY,),
        review="NEUTRAL",
        checks=[
            _check("smoke", None, status="IN_PROGRESS"),
            _check("test", None, status="QUEUED"),
        ],
    )
    calls, out = _run(tmp_path, [pending_smoke], timelines={1: _declaration()})
    assert calls == []
    assert "deferring review-requested until preflight passes (smoke=PENDING)" in out

    # Production fleet config passes `smoke` via FLEET_QUEUE_REQUIRED_CHECKS (JSON
    # array) with PR_QUEUE_REQUIRED_CHECKS empty: an empty rollup on a fresh push
    # still defers review-requested because smoke=MISSING.
    missing_smoke = _declared(labels=(READY,), review="NEUTRAL", checks=[])
    calls, out = _run(
        tmp_path,
        [missing_smoke],
        timelines={1: _declaration()},
        PR_QUEUE_REQUIRED_CHECKS="",
        FLEET_QUEUE_REQUIRED_CHECKS='["dashboard", "smoke", "test (3.12)"]',
    )
    assert calls == []
    assert "deferring review-requested until preflight passes (smoke=MISSING)" in out

    # PR_QUEUE_REQUIRED_CHECKS="smoke" also defers on empty rollup.
    calls, out = _run(
        tmp_path,
        [missing_smoke],
        timelines={1: _declaration()},
        PR_QUEUE_REQUIRED_CHECKS="smoke",
    )
    assert calls == []
    assert "deferring review-requested until preflight passes (smoke=MISSING)" in out

    # Non-smoke enrolled repos (e.g. fleet-ops, unitares-host-adapter) without
    # `smoke` in required checks or rollup still request review immediately.
    calls, _ = _run(
        tmp_path,
        [_declared(labels=(READY,), review="NEUTRAL", checks=[_check("test", None, status="IN_PROGRESS")])],
        timelines={1: _declaration()},
        PR_QUEUE_REQUIRED_CHECKS="",
        FLEET_QUEUE_REQUIRED_CHECKS='["test", "review"]',
    )
    assert calls == [f"pr edit 1 -R o/r --add-label {REQUESTED}"]

    # Missing second family (`review=ACTION_REQUIRED`) also defers review-requested
    # while `smoke` is pending, while still posting the declared-review notice.
    ar_pending_smoke = _declared(
        labels=(READY,),
        review="ACTION_REQUIRED",
        checks=[_check("smoke", None, status="IN_PROGRESS")],
    )
    calls, out = _run(
        tmp_path,
        [ar_pending_smoke],
        timelines={1: _declaration()},
        PR_QUEUE_NOTIFY="1",
    )
    notices = _notices(calls)
    assert len(notices) == 1 and "declared-review" in notices[0]
    assert [c for c in calls if c not in notices] == []
    assert "deferring review-requested until preflight passes (smoke=PENDING)" in out

    # Once `smoke` passes, request review immediately even while slower tests still run.
    green_smoke = _declared(
        labels=(READY,),
        review="NEUTRAL",
        checks=[_check("smoke"), _check("test", None, status="IN_PROGRESS")],
    )
    calls, _ = _run(tmp_path, [green_smoke], timelines={1: _declaration()})
    assert calls == [f"pr edit 1 -R o/r --add-label {REQUESTED}"]


def test_review_preflight_checks_env_override_and_opt_out(tmp_path: Path) -> None:
    # Explicit empty PR_QUEUE_REVIEW_PREFLIGHT_CHECKS disables the automatic smoke wait.
    pending_smoke = _declared(
        labels=(READY,),
        review="NEUTRAL",
        checks=[_check("smoke", None, status="IN_PROGRESS")],
    )
    calls, _ = _run(
        tmp_path,
        [pending_smoke],
        timelines={1: _declaration()},
        PR_QUEUE_REVIEW_PREFLIGHT_CHECKS="",
        FLEET_QUEUE_REQUIRED_CHECKS='["smoke"]',
    )
    assert calls == [f"pr edit 1 -R o/r --add-label {REQUESTED}"]

    # Custom preflight checks defer until every named check concludes SUCCESS.
    waiting_validate = _declared(
        labels=(READY,),
        review="NEUTRAL",
        checks=[_check("smoke"), _check("validate", None, status="IN_PROGRESS")],
    )
    calls, out = _run(
        tmp_path,
        [waiting_validate],
        timelines={1: _declaration()},
        PR_QUEUE_REVIEW_PREFLIGHT_CHECKS="smoke validate",
    )
    assert calls == []
    assert "deferring review-requested until preflight passes (validate=PENDING)" in out

    ready_both = _declared(
        labels=(READY,),
        review="NEUTRAL",
        checks=[_check("smoke"), _check("validate")],
    )
    calls, _ = _run(
        tmp_path,
        [ready_both],
        timelines={1: _declaration()},
        PR_QUEUE_REVIEW_PREFLIGHT_CHECKS="smoke validate",
    )
    assert calls == [f"pr edit 1 -R o/r --add-label {REQUESTED}"]


def test_queued_prs_do_not_defer_review_request_and_cannot_deadlock_recovery(tmp_path: Path) -> None:
    # Step 4 (queued ready PRs) stays ungated by review preflight: ready PRs
    # are already swept without `review-requested`, and deferring on a failed
    # `smoke` in Step 4 would deadlock queued `review=ACTION_REQUIRED` / `BEHIND`
    # PRs before their rerun/update recovery paths run.
    _review_policy(tmp_path, "src/identity/*")
    for checks in (
        [_check("smoke", "FAILURE"), _check("review", "ACTION_REQUIRED", run=5)],
        [_check("smoke", "FAILURE"), _check("review", "NEUTRAL", run=5)],
    ):
        pr_queued = _pr(1, head="aaa", state="BEHIND", review=None, checks=checks)
        calls, _ = _run(
            tmp_path,
            [pr_queued],
            compares={"aaa": AUTH},
            PR_QUEUE_REQUIRED_CHECKS="",
            FLEET_QUEUE_REQUIRED_CHECKS='["smoke", "test (3.12)"]',
        )
        assert calls == [f"pr edit 1 -R o/r --add-label {REQUESTED}"]

    # A declared draft that ALREADY carries `review-requested` (e.g. from a prior
    # head) keeps its label untouched while waiting for checks on the new head.
    already_labelled = _declared(
        labels=(READY, REQUESTED),
        review="NEUTRAL",
        checks=[_check("smoke", None, status="IN_PROGRESS")],
    )
    calls, _ = _run(tmp_path, [already_labelled], timelines={1: _declaration()})
    assert calls == []


@pytest.mark.parametrize("review", ["NEUTRAL", None])
def test_unlisted_capability_pr_is_not_armed_without_passing_review(tmp_path: Path, review: str | None) -> None:
    checks = [] if review is None else [_check("review", review, run=5)]
    pr = _pr(1, head="aaa", body="Adds a tool.\n\nClassification: capability\n", review=None, checks=checks)
    calls, out = _run(tmp_path, [pr], compares={"aaa": PLAIN}, PR_QUEUE_REQUIRED_CHECKS="")
    assert not [c for c in calls if "--auto" in c]
    assert "required on a capability PR" in out
    if review == "NEUTRAL":
        assert calls == [f"pr edit 1 -R o/r --add-label {REQUESTED}"]
    else:
        assert calls == []


def test_unlisted_pr_reclassified_to_capability_mid_tick_is_not_armed(tmp_path: Path) -> None:
    # Snapshot shows `Classification: fix` with a passing review (single-family
    # on a fix PR), while the live pre-arm read shows `Classification: capability`.
    pr = _pr(1, head="aaa", body="Fixes bug.\n\nClassification: fix\n", review="SUCCESS")
    (tmp_path / "gh").mkdir()
    (tmp_path / "gh" / "prs_live.json").write_text(
        json.dumps([{**pr, "body": "Adds a tool.\n\nClassification: capability\n"}])
    )
    calls, out = _run(tmp_path, [pr], compares={"aaa": PLAIN}, PR_QUEUE_REQUIRED_CHECKS="")
    assert not [c for c in calls if "--auto" in c]
    assert "#1 became classified as capability since this tick began" in out


def test_capability_pr_requires_review_check_matching_current_body_before_arming(tmp_path: Path) -> None:
    cap_body = "Adds a tool.\n\nClassification: capability\n"
    fix_body = "Fixes bug.\n\nClassification: fix\n"
    pr = _pr(1, head="aaa", body=cap_body, review="SUCCESS")

    # 1. Reclassified fix -> capability BEFORE the tick's initial snapshot:
    # review=SUCCESS on the head only evaluated the old `fix` body (capability=0),
    # so the queue must NOT arm it even though snapshot and live bodies match.
    d_stale = tmp_path / "stale_fix_review"
    d_stale.mkdir()
    _review_cap_check(d_stale, fix_body, sha="aaa", capability=False)
    calls_stale, out_stale = _run(d_stale, [pr], compares={"aaa": PLAIN}, PR_QUEUE_REQUIRED_CHECKS="")
    assert not [c for c in calls_stale if "--auto" in c]
    assert "has not yet evaluated the current capability PR body" in out_stale

    # 2. Already-armed PR reclassified to capability with stale fix review is disarmed.
    d_armed = tmp_path / "armed_stale"
    d_armed.mkdir()
    _review_cap_check(d_armed, fix_body, sha="aaa", capability=False)
    pr_armed = _pr(1, head="aaa", body=cap_body, review="SUCCESS", armed_min_ago=10)
    calls_armed, out_armed = _run(d_armed, [pr_armed], compares={"aaa": PLAIN}, arms={1: 10}, PR_QUEUE_REQUIRED_CHECKS="")
    assert calls_armed and calls_armed[0] == "pr merge 1 -R o/r --disable-auto"
    assert "has not yet evaluated the current capability PR body" in out_armed

    # 3. Body edit on a capability PR mid-tick defers arming even when snapshot check matched.
    d1 = tmp_path / "edited"
    (d1 / "gh").mkdir(parents=True)
    _review_cap_check(d1, cap_body, sha="aaa", capability=True)
    (d1 / "gh" / "prs_live.json").write_text(
        json.dumps([{**pr, "body": cap_body + "\nEdited mid-tick.\n"}])
    )
    calls, out = _run(d1, [pr], compares={"aaa": PLAIN}, PR_QUEUE_REQUIRED_CHECKS="")
    assert not [c for c in calls if "--auto" in c]
    assert "#1 body changed on a capability PR since this tick began" in out

    # 4. Unchanged capability PR whose review check evaluated THIS body under capability=1 arms.
    d2 = tmp_path / "unchanged"
    d2.mkdir()
    _review_cap_check(d2, cap_body, sha="aaa", capability=True)
    calls_ok, _ = _run(d2, [pr], compares={"aaa": PLAIN}, PR_QUEUE_REQUIRED_CHECKS="")
    assert any("--auto" in c for c in calls_ok)


def test_capability_body_marker_format_matches_review_gate() -> None:
    import sys
    repo_root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(repo_root / "scripts" / "dev"))
    import review_gate as rg
    body = "Adds a tool.\n\nClassification: capability\n"
    marker = rg.review_check_body_marker(body, capability=True)
    script = (repo_root / "scripts" / "ops" / "pr-babysitter.sh").read_text()
    assert 'marker="<!-- unitares-review-check body_sha256=${body_sha} capability=1 -->"' in script
    assert marker.startswith("<!-- unitares-review-check body_sha256=")
    assert marker.endswith(" capability=1 -->")

