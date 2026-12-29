"""Turn GitHub API JSON into ``github.*`` events. Pure functions, no I/O.

Every event is one fact with a fingerprint that names that fact and nothing
else, so reading GitHub again does not produce it twice. ``<repo>`` in a
fingerprint is GitHub's numeric repository id, which a rename or a change of
letter case in the configured name does not move:

========================  ==================================================
``github.pr_opened``      ``<repo>#<pr>:opened`` (opening is not a GitHub
                          timeline event, so there is no event id to use)
``github.pr_merged``      ``<repo>#<pr>:state:<timeline event id>``
``github.pr_closed``      same; the ``closed`` event GitHub emits alongside
``github.pr_reopened``    a merge is folded into ``pr_merged``
``github.ci_result``      Actions: ``<repo>#<pr>:ci:<run id>:<attempt>``;
                          another check app:
                          ``<repo>#<pr>:check:<check run id>:<conclusion>``
``github.review_record``  ``<repo>#<pr>:review:<comment id>``
``github.claim_checked``  ``<repo>#<pr>:claim:<checkin state id>:<status>``
                          (``open`` on CI disagreement, ``closed`` on fix)
========================  ==================================================

``agent_uuid`` on an event is the subject: the agent the pull request's footer
names. ``pr_author`` is GitHub's own record of who opened the pull request, so
a reader can tell a footer the agent's own tooling wrote from one a stranger
typed. The producer (this observer) is recorded separately by the writer.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Collection, Iterable, Mapping
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from typing import Any

from agents.github_observer.footer import visible_paragraph_lines

EVENT_PREFIX = "github."
EVENT_TYPES = frozenset(
    EVENT_PREFIX + name
    for name in (
        "pr_opened",
        "pr_merged",
        "pr_closed",
        "pr_reopened",
        "ci_result",
        "review_record",
        "claim_checked",
    )
)

CLAIM_STATUSES = frozenset({"open", "closed"})
CLAIM_CLOSED_BY = frozenset({"agent_checkin", "pr_body_edit", "ci_passed"})
DEFAULT_CLAIM_WINDOW = timedelta(minutes=120)
CI_SUCCESS_CONCLUSIONS = frozenset({"success"})
CI_FAILURE_CONCLUSIONS = frozenset({"failure", "timed_out", "startup_failure"})
CI_VERDICT_CONCLUSIONS = CI_SUCCESS_CONCLUSIONS | CI_FAILURE_CONCLUSIONS

REVIEW_MARKER = "unitares-review v1"
REVIEW_VERDICTS = frozenset({"CLEAN", "FINDINGS", "FAILED"})
# The author associations whose marker comment the review gate admits
# (``TRUSTED_ASSOCIATIONS`` in ``scripts/dev/review_gate.py``; a test pins the
# two together). A registered App is admitted through ``trusted_apps``.
TRUSTED_ASSOCIATIONS = frozenset({"OWNER", "MEMBER", "COLLABORATOR"})
ACTIONS_APP_SLUG = "github-actions"
# The repository's own review check restates what review records already carry.
DEFAULT_SKIPPED_CHECKS = frozenset({"review"})
# A run waiting for someone to approve it lists as completed with this
# conclusion, then finishes under the same run id and attempt. It is not a
# result, and reporting it would use up the fingerprint the result needs.
_ACTIONS_NOT_A_RESULT = frozenset({"action_required"})

_RECORD_RE = re.compile(r"<!--\s*" + re.escape(REVIEW_MARKER) + r"\s+(?P<attrs>[^>]*?)\s*-->")
_FOOTER_RE = re.compile(
    r"UNITARES agent:[ \t]*"
    r"(?P<uuid>[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12})",
    re.IGNORECASE,
)
_STATE_EVENTS = {"merged": "pr_merged", "closed": "pr_closed", "reopened": "pr_reopened"}


class MalformedPullRequest(ValueError):
    """A pull request object lacks a field every fingerprint needs."""


def repo_key(pr: Mapping[str, Any]) -> str:
    """GitHub's numeric id of the repository the pull request targets."""
    repo_id = ((pr.get("base") or {}).get("repo") or {}).get("id")
    if type(repo_id) is not int:
        raise MalformedPullRequest("pull request has no base.repo.id")
    return str(repo_id)


def _number(pr: Mapping[str, Any]) -> int:
    number = pr.get("number")
    if type(number) is not int:
        raise MalformedPullRequest("pull request has no number")
    return number


def ci_fingerprint(pr: Mapping[str, Any], run_id: int, attempt: int) -> str:
    return f"{repo_key(pr)}#{_number(pr)}:ci:{int(run_id)}:{int(attempt)}"


def run_names_pr(run: Mapping[str, Any], pr: Mapping[str, Any]) -> bool:
    """Whether a workflow run's own ``pull_requests`` association names this
    pull request, by number and by the numeric id of its base repository.

    A run on a head the agent later amended, rebased or force-pushed away is
    no longer in the PR's commit list, but its association can still name the
    PR (GitHub fills it while the PR is open). The base repository id is
    required: GitHub also lists pull requests of other repositories (a
    fork's) whose head is this branch.
    """
    number, repo_id = _number(pr), int(repo_key(pr))
    for assoc in run.get("pull_requests") or []:
        if not isinstance(assoc, Mapping):
            continue
        base_repo = (assoc.get("base") or {}).get("repo") or {}
        if assoc.get("number") == number and base_repo.get("id") == repo_id:
            return True
    return False


def run_belongs_to_pr(run: Mapping[str, Any], pr: Mapping[str, Any], shas: Iterable[str]) -> bool:
    """A run counts for a pull request when its head commit is one of the PR's
    commits, or when GitHub explicitly associates the run with the PR."""
    return run.get("head_sha") in set(shas) or run_names_pr(run, pr)


def agent_uuid_from_body_html(body_html: str | None) -> str | None:
    """The agent a pull request's footer names, or ``None``.

    Read from GitHub's own rendering of the body (``body_html``, served with
    the ``application/vnd.github.full+json`` media type). The footer is a
    ``UNITARES agent: <uuid>`` line a reader of the rendered body sees as the
    author's own (see ``agents.github_observer.footer``). The last one wins:
    the delivery contract keeps the opening author's signature last, and a
    successor's above it. Raises ``footer.UnrenderedHTML`` (a ``ValueError``)
    for HTML that is not GitHub's balanced output.
    """
    found: str | None = None
    for line in visible_paragraph_lines(body_html or ""):
        match = _FOOTER_RE.fullmatch(line)
        if match:
            found = match.group("uuid").lower()
    return found


def parse_review_marker(body: str | None) -> dict[str, Any] | None:
    """The first review-gate marker in a comment body, as its raw attributes.

    Tokenised as the gate's ``parse_record`` does. Returns ``None`` when there
    is no marker or its verdict is not one the gate writes. ``disposed`` is a
    flag, not a count. ``head_sha`` is ``None`` for a legacy record written
    before the gate recorded ``head=``.
    """
    match = _RECORD_RE.search(body or "")
    if not match:
        return None
    attrs = dict(kv.split("=", 1) for kv in match.group("attrs").split() if "=" in kv)
    verdict = attrs.get("verdict")
    if verdict not in REVIEW_VERDICTS or not attrs.get("key"):
        return None
    try:
        findings = int(attrs.get("findings", "0"))
    except ValueError:
        return None
    return {
        "key": attrs["key"],
        "verdict": verdict,
        "findings": findings,
        "disposed": attrs.get("disposed") == "1",
        "reviewer": attrs.get("reviewer") or None,
        "head_sha": attrs.get("head") or None,
    }


def trusted_actor(obj: Mapping[str, Any], trusted_apps: Mapping[int, int]) -> bool:
    """Whether GitHub's own provenance for a comment or pull request is one the
    review gate admits (its ``trusted_review_comment``).

    Never a login or a body claiming an App: an owner, member or collaborator,
    or a bot acting through an App whose id the deployment registered together
    with that App's bot actor id.
    """
    if obj.get("author_association") in TRUSTED_ASSOCIATIONS:
        return True
    app = obj.get("performed_via_github_app")
    user = obj.get("user")
    if not isinstance(app, Mapping) or not isinstance(user, Mapping):
        return False
    app_id, actor_id = app.get("id"), user.get("id")
    return (
        type(app_id) is int
        and type(actor_id) is int
        and user.get("type") == "Bot"
        and trusted_apps.get(app_id) == actor_id
    )


trusted_review_comment = trusted_actor


def trusted_pr_author(pr: Mapping[str, Any], trusted_apps: Mapping[int, int]) -> bool:
    """Whether the pull request was opened by someone whose footer can be taken
    as the agent's own.

    A pull request carries no ``performed_via_github_app``, so a registered
    App is recognised by its bot actor id alone.
    """
    if pr.get("author_association") in TRUSTED_ASSOCIATIONS:
        return True
    user = pr.get("user")
    if not isinstance(user, Mapping):
        return False
    actor_id = user.get("id")
    return (
        type(actor_id) is int
        and user.get("type") == "Bot"
        and actor_id in set(trusted_apps.values())
    )


def _pr_author(pr: Mapping[str, Any]) -> dict[str, Any]:
    user = pr.get("user") if isinstance(pr.get("user"), Mapping) else {}
    return {
        "association": pr.get("author_association"),
        "id": user.get("id"),
        "type": user.get("type"),
    }


def _base(event: str, repo: str, pr: Mapping[str, Any], agent_uuid: str, **fields: Any) -> dict:
    return {
        "type": EVENT_PREFIX + event,
        "agent_uuid": agent_uuid,
        "repo": repo,
        "pr": _number(pr),
        "pr_author": _pr_author(pr),
        **fields,
    }


def pr_state_events(
    repo: str,
    pr: Mapping[str, Any],
    timeline: Iterable[Mapping[str, Any]],
    agent_uuid: str,
    *,
    tested_head_sha: str | None = None,
) -> list[dict]:
    """The PR's opening and each later merge, close and reopen.

    ``head_sha_at_observation`` is the head when the observer read the pull
    request, not the head at the moment of the event, which GitHub's timeline
    does not record. When pre-merge CI or review observations established the
    exact PR commit tested before ``merged_at``, ``tested_head_sha`` is carried
    on ``github.pr_merged`` as ``head_sha`` (never inferred from the post-merge
    branch tip).
    """
    prefix = f"{repo_key(pr)}#{_number(pr)}"
    head_sha = (pr.get("head") or {}).get("sha")
    events = [
        _base(
            "pr_opened",
            repo,
            pr,
            agent_uuid,
            head_sha_at_observation=head_sha,
            observed_at=pr.get("created_at"),
            fingerprint=f"{prefix}:opened",
        )
    ]
    changes = [e for e in timeline if e.get("event") in _STATE_EVENTS and e.get("id") is not None]
    merged = pr.get("merged_at") is not None or any(e["event"] == "merged" for e in changes)
    folded_close = None
    if merged:
        # A merged pull request cannot be reopened, so its last ``closed`` is
        # the one GitHub emits alongside the merge, whatever its timestamp.
        closes = [e for e in changes if e["event"] == "closed"]
        folded_close = closes[-1]["id"] if closes else None
    for change in changes:
        if change["event"] == "closed" and change["id"] == folded_close:
            continue
        event = _base(
            _STATE_EVENTS[change["event"]],
            repo,
            pr,
            agent_uuid,
            head_sha_at_observation=head_sha,
            observed_at=change.get("created_at"),
            fingerprint=f"{prefix}:state:{change['id']}",
        )
        if change["event"] == "merged":
            event["merge_commit_sha"] = change.get("commit_id")
            if tested_head_sha:
                event["head_sha"] = tested_head_sha
        events.append(event)
    return events


def tested_merge_head_sha(
    pr: Mapping[str, Any],
    ci_result_events: Iterable[Mapping[str, Any]],
    review_record_events: Iterable[Mapping[str, Any]] = (),
    *,
    pr_commit_shas: Iterable[str] = (),
    merged_at: str | None = None,
) -> str | None:
    """Return the PR's merged tip SHA iff pre-merge CI/review verified that exact commit.

    Checks only the final commit in ``pr_commit_shas`` when the PR commit
    listing is complete (refusing GitHub's 250-commit listing cap when the
    true tip cannot be confirmed). Evaluates all pre-merge ``ci_result``
    events on that SHA grouped by workflow/check so an unrecovered failure in
    one workflow vetoes another workflow's green check (e.g. lint passing
    while tests fail on an admin-merged PR).
    """
    ordered_commits = [str(s) for s in pr_commit_shas if s]
    if not ordered_commits:
        return None
    total_pr_commits = pr.get("commits")
    if isinstance(total_pr_commits, int) and total_pr_commits > len(ordered_commits):
        return None
    target_sha = ordered_commits[-1]
    observed_branch_tip = (pr.get("head") or {}).get("sha")
    if len(ordered_commits) >= 250 and observed_branch_tip != target_sha:
        return None

    effective_merged_at = merged_at if merged_at is not None else pr.get("merged_at")
    if not isinstance(effective_merged_at, str) or not effective_merged_at:
        return None

    latest_ci_by_check: dict[tuple[str, str, str, str], tuple[tuple[str, int, int], str]] = {}
    for idx, ev in enumerate(ci_result_events):
        if ev.get("head_sha") != target_sha:
            continue
        obs = ev.get("observed_at")
        if not isinstance(obs, str) or not obs or obs > effective_merged_at:
            continue
        conclusion = str(ev.get("conclusion") or "").strip().lower()
        if not conclusion:
            continue
        source = str(ev.get("source") or "ci")
        raw_app = ev.get("app")
        if source == "check":
            app_id = (
                str(raw_app)
                if raw_app
                else f"unattributed-check-{ev.get('check_run_id') if ev.get('check_run_id') is not None else idx}"
            )
        else:
            app_id = str(raw_app or "")
        run_scope = (
            str(ev["run_id"])
            if source == "actions" and ev.get("run_id") is not None
            else ""
        )
        check_name = str(
            ev.get("workflow")
            or ev.get("check_run_id")
            or ev.get("run_id")
            or f"unnamed-{idx}"
        )
        attempt = int(ev.get("attempt") or 0)
        check_seq = int(ev.get("check_run_id") or 0)
        order_key = (obs, attempt, check_seq)
        key = (source, app_id, run_scope, check_name)
        prev = latest_ci_by_check.get(key)
        if prev is None or order_key >= prev[0]:
            latest_ci_by_check[key] = (order_key, conclusion)

    non_failing_conclusions = {"success", "neutral", "skipped"}
    if latest_ci_by_check:
        latest_conclusions = [c for _ord, c in latest_ci_by_check.values()]
        if any(c not in non_failing_conclusions for c in latest_conclusions):
            return None
        if any(c == "success" for c in latest_conclusions):
            return target_sha

    has_clean_review = False
    for ev in review_record_events:
        if ev.get("head_sha") != target_sha:
            continue
        obs = ev.get("observed_at")
        if not isinstance(obs, str) or not obs or obs > effective_merged_at:
            continue
        verdict = str(ev.get("verdict") or "").strip().upper()
        findings_n = int(ev.get("findings") or 0)
        disposed = bool(ev.get("disposed"))
        # review_record carries raw marker attributes (raw=True) without the
        # comment body needed to check review_gate.dispositions_complete, so any
        # FINDINGS record (including disposed=True) or non-zero finding count on
        # target_sha blocks review-only accreditation.
        if verdict == "FINDINGS" or findings_n > 0:
            return None
        if verdict == "CLEAN" and not disposed and bool(ev.get("key")):
            has_clean_review = True

    if has_clean_review:
        return target_sha
    return None


def ci_events(
    repo: str,
    pr: Mapping[str, Any],
    workflow_runs: Iterable[Mapping[str, Any]],
    check_runs: Iterable[Mapping[str, Any]],
    agent_uuid: str,
    *,
    pr_commit_shas: Iterable[str],
    failed_jobs: Mapping[tuple[int, int], list[str]] | None = None,
    skipped_checks: Iterable[str] = DEFAULT_SKIPPED_CHECKS,
) -> list[dict]:
    """One event per completed Actions run attempt and per other-app check.

    ``workflow_runs`` holds one object per attempt. GitHub's run list carries
    only each run's latest attempt, so the caller adds the earlier ones.

    A run counts for this pull request when its head commit is one of the
    PR's commits (a branch name can be reused, a commit cannot), or when
    GitHub's own ``pull_requests`` association names this PR, which keeps the
    results of heads that were later amended or force-pushed away. Check runs
    the Actions app created are left to their workflow run.
    """
    prefix = f"{repo_key(pr)}#{_number(pr)}"
    shas = set(pr_commit_shas)
    head_sha = (pr.get("head") or {}).get("sha")
    if head_sha:
        shas.add(head_sha)
    skipped = set(skipped_checks)
    failed_jobs = failed_jobs or {}
    events: list[dict] = []
    for run in workflow_runs:
        if run.get("status") != "completed" or not run_belongs_to_pr(run, pr, shas):
            continue
        if run.get("name") in skipped or run.get("conclusion") in _ACTIONS_NOT_A_RESULT:
            continue
        run_id, attempt = int(run["id"]), int(run.get("run_attempt") or 1)
        events.append(
            _base(
                "ci_result",
                repo,
                pr,
                agent_uuid,
                head_sha=run.get("head_sha"),
                source="actions",
                workflow=run.get("name"),
                run_id=run_id,
                attempt=attempt,
                conclusion=run.get("conclusion"),
                failed_jobs=sorted(failed_jobs.get((run_id, attempt), [])),
                observed_at=run.get("updated_at"),
                fingerprint=ci_fingerprint(pr, run_id, attempt),
            )
        )
    for check in check_runs:
        app = (check.get("app") or {}).get("slug")
        if check.get("status") != "completed" or app == ACTIONS_APP_SLUG:
            continue
        if check.get("name") in skipped or check.get("head_sha") not in shas:
            continue
        check_id, conclusion = int(check["id"]), check.get("conclusion")
        events.append(
            _base(
                "ci_result",
                repo,
                pr,
                agent_uuid,
                head_sha=check.get("head_sha"),
                source="check",
                app=app,
                workflow=check.get("name"),
                check_run_id=check_id,
                conclusion=conclusion,
                failed_jobs=[],
                observed_at=check.get("completed_at"),
                # An app may rewrite a completed check run with a new conclusion.
                fingerprint=f"{prefix}:check:{check_id}:{conclusion}",
            )
        )
    return events


def review_events(
    repo: str,
    pr: Mapping[str, Any],
    comments: Iterable[Mapping[str, Any]],
    agent_uuid: str,
    *,
    trusted_apps: Mapping[int, int],
) -> tuple[list[dict], int]:
    """Review records on the PR, and how many marker comments were not admitted.

    Every admitted record comment is its own fact: a disposition, a second
    model family on the same head, a FAILED record and its retry all stay.
    The fields are the marker's raw values (``raw: true``); the gate's own
    reading adjusts some of them, so a reader applies the gate's rules.
    """
    prefix = f"{repo_key(pr)}#{_number(pr)}"
    events: list[dict] = []
    untrusted = 0
    for comment in comments:
        record = parse_review_marker(comment.get("body"))
        if record is None or type(comment.get("id")) is not int:
            continue
        if not trusted_review_comment(comment, trusted_apps):
            untrusted += 1
            continue
        events.append(
            _base(
                "review_record",
                repo,
                pr,
                agent_uuid,
                **record,
                raw=True,
                comment_id=comment["id"],
                observed_at=comment.get("created_at"),
                fingerprint=f"{prefix}:review:{comment['id']}",
            )
        )
    return events, untrusted


# --- Stage 2: github.claim_checked ----------------------------------------

_SUBJECT_WORDS = (
    r"(?:tests?|test\s+suites?|suites?|pytest|vitest|mix\s+test|ci|checks?|builds?|pipelines?)"
)
_PREDICATE_PASS_ADJS = r"(?:passing|green|clean)"
_COPULA_WORDS = (
    r"(?:is|are|was|were|look(?:s)?|seem(?:s)?|appear(?:s)?|came\s+back|stayed|remained|ran)"
)
_CLAIM_ADVERBS = r"(?:all|now|still|locally|completely|fully)"
# Intransitive/predicative boundary so descriptions of work ("Added tests for
# clean shutdown", "Added tests for passing args", "Tests pass invalid tokens")
# do not register as CI/test outcome claims.
_INTRANSITIVE_TAIL = (
    r"(?=$|[.,;:!?\)\]\u2026]|\s*\(|\s+(?:"
    r"and|or|but|so|locally|now|again|cleanly|here|too|yet|already|"
    r"on|in|at|with|without|under|after|before|across|from|"
    r"for\s+(?:pr|merge|review|now)|[—–-]"
    r")(?!\w))"
)
_INTRANSITIVE_FAILURE_TAIL = (
    r"(?=$|[.,;:!?\)\]\u2026]|\s*\(|\s+(?:"
    r"and|or|but|so|because|while|when|locally|now|again|twice|still|yet|already|"
    r"here|too|intermittently|consistently|"
    r"on|in|at|with|without|under|after|before|during|across|from|due\s+to|"
    r"for\s+(?:pr|me|this|all|now)|[—–-]"
    r")(?!\w))"
)
_TOPIC_PREFIX_TAIL_RE = re.compile(
    r"\b(?:for|of|about|around|covering|handling|testing|verifying|checking|exercising|"
    r"renders?|rendering|shows?|showing|displays?|parse[sd]?|parsing|supports?|supporting)"
    r"(?:\s+(?:a|an|the))?\s*$",
    re.IGNORECASE,
)
_PRE_PASS_START_RE = re.compile(r"^(?:passing|green)\s+", re.IGNORECASE)
_NOUN_MODIFIER_PREFIX_RE = re.compile(r"\b(?:a|an|the|for|of|with|in)\s*$", re.IGNORECASE)
_TRIAGE_NOUN_NOISE_RE = re.compile(
    r"\b(?:for|of|about|helpers?|handlers?|polic(?:y|ies)|logic|loops?|limits?|"
    r"flags?|configs?|options?|scripts?|tools?|modules?)\b",
    re.IGNORECASE,
)

DEFAULT_CLAIM_PATTERN = re.compile(
    rf"(?:\b{_SUBJECT_WORDS}\b[^,;!\n.]{{0,35}}?\b(?:passed|succeed(?:ed|s)){_INTRANSITIVE_TAIL}"
    rf"|\b{_SUBJECT_WORDS}\b(?![^,;!\n.]{{0,35}}?\bthat\s+pass(?:es)?\b)[^,;!\n.]{{0,35}}?\bpass(?:es)?{_INTRANSITIVE_TAIL}"
    rf"|\b{_SUBJECT_WORDS}\b(?:\s+{_CLAIM_ADVERBS}|[^,;!\n.]{{0,35}}?\b{_COPULA_WORDS}(?:\s+{_CLAIM_ADVERBS})?)?\s+{_PREDICATE_PASS_ADJS}{_INTRANSITIVE_TAIL}"
    rf"|\b(?:all\s+)?(?:passing|green)\s+{_SUBJECT_WORDS}{_INTRANSITIVE_TAIL}"
    rf"|(?<!\bwe\s)(?<!\bthey\s)(?<!\byou\s)\ball\s+(?:checks?\s+|tests?\s+|test\s+suites?\s+|suites?\s+|ci\s+)?(?:green|passing|pass(?:ed)?){_INTRANSITIVE_TAIL}"
    rf"|(?:^|(?<=[\s(\[,]))([1-9]\d*)\s*(?:/|\bof\b|\bout\s+of\b)\s*\1\s+(?:(?:{_SUBJECT_WORDS})\s+)?(?:pass(?:ed|ing)?|green|succeed(?:ed)?){_INTRANSITIVE_TAIL}"
    rf"|\b\d+\s+passed\s*,\s*(?:0|zero)\s+failed\b"
    rf"|\b(?:0|zero|no)\s+(?:(?:test|ci|check|build|lint|suite|pytest|vitest|pipeline)s?\s+(?:failures?|errors?)|failing\s+{_SUBJECT_WORDS})\b"
    rf"|\bready\s+(?:to\s+merge|for\s+merge|for\s+review|to\s+ship|to\s+land)\b)",
    re.IGNORECASE,
)

_CORRECTION_SUBJECT_WORDS = (
    r"(?:[\w./-]*test[\w./-]*\.(?:py|exs?|js|ts)|"
    r"tests?|test\s+suites?|suites?|pytest|vitest|mix\s+test|ci|checks?|builds?|"
    r"pipelines?|jobs?|smoke|lint|shard\s*\d*)"
)
_FINITE_FAILURE_VERBS = (
    r"(?:fail(?:ed|s)?(?!\s+(?:modes?|safe|over|fast)\b)|broke|error(?:ed)?(?:\s+out)?|"
    r"crash(?:ed|es)?|(?:timed|time)\s+out|regress(?:ed)?)"
)
_PREDICATE_FAILURE_ADJS = (
    r"(?:failing|broken|red|flaky|erroring|crashing|regressing|timing\s+out)"
)
_CORRECTION_STATE_BEFORE = r"(?:fail(?:ed|ing)|broken|flaky|red)"
_PRE_FAILURE_START_RE = re.compile(rf"^{_CORRECTION_STATE_BEFORE}\s+", re.IGNORECASE)
_CORRECTION_FAILURE_NOUNS = r"(?:failures?|breakages?|timeouts?)"
_CORRECTION_REPAIR_VERBS = r"(?:fix(?:ed|es|ing)?|repair(?:ed|s|ing)?|resolv(?:ed|es|ing)?)"
_CORRECTION_TRIAGE_VERBS = (
    r"(?:rerun|re-run(?:ning)?|reran|retried|retry(?:ing)?|"
    r"investigat(?:e|ed|ing)|debug(?:ged|ging)?)"
)
_TRIAGE_START_RE = re.compile(rf"^{_CORRECTION_TRIAGE_VERBS}\b", re.IGNORECASE)
_LOCATION_FAILURE_PHRASE = (
    rf"(?:(?<!\bfor\s)(?<!\bof\s)(?<!\babout\s)(?<!\bthat\s)(?<!\bwhich\s)"
    rf"\b(?:{_FINITE_FAILURE_VERBS}"
    rf"|(?:(?:{_COPULA_WORDS}|still|remain(?:s|ed)?)\s+)?{_PREDICATE_FAILURE_ADJS})"
    rf"\s+(?:in|on|under|during)\s+(?:the\s+)?(?:{_CORRECTION_SUBJECT_WORDS}|github\s+actions)\b)"
)
_NEGATED_PASS_RETRACTION = (
    rf"(?:\b{_CORRECTION_SUBJECT_WORDS}\b[^,;!\n.]{{0,25}}?"
    r"(?:\b(?:did|do|does|has|have|had|could|would|will|can)\s+not|\bcannot"
    r"|(?:\bdid|\bdo|\bdoes|\bhas|\bhave|\bhad|\bcould|\bwould|\bwo|\bca)n['\u2019]t"
    r"|\bnever)\s+(?:yet\s+)?(?:pass(?:ed)?|succeed(?:ed)?|turn(?:ed)?\s+green)"
    rf"{_INTRANSITIVE_FAILURE_TAIL}"
    r"|(?:\b(?:did|do|does|has|have|had|could|would|will|can)\s+not|\bcannot"
    r"|(?:\bdid|\bdo|\bdoes|\bhas|\bhave|\bhad|\bcould|\bwould|\bwo|\bca)n['\u2019]t"
    r"|\bnever)\s+(?:yet\s+)?(?:pass(?:ed)?|succeed(?:ed)?|turn(?:ed)?\s+green)"
    rf"\s+(?:in|on|under|during)\s+(?:the\s+)?(?:{_CORRECTION_SUBJECT_WORDS}|github\s+actions)\b"
    rf"|\bnone\s+of\s+(?:the\s+)?{_CORRECTION_SUBJECT_WORDS}\s+(?:pass(?:ed)?|succeed(?:ed)?)"
    rf"{_INTRANSITIVE_FAILURE_TAIL})"
)
_CLAIM_ARTIFACT_NOUNS = r"(?:claim|report|checkin|check-in|status)"
_CLAIM_UI_TAIL_GUARD = (
    r"(?![ \t]+(?:displays?|templates?|pages?|views?|badges?|columns?|fields?|"
    r"endpoints?|handlers?|helpers?|formats?|schemas?|icons?|ui|modals?)\b)"
)
_EXPLICIT_RETRACTION_PATTERN = re.compile(
    rf"(?:\b(?:retract(?:ed|ing)?|misreport(?:ed|ing)?)\s+"
    rf"(?:(?:the|my|our)\s+)?(?:(?:earlier|prior|previous)\s+)?"
    rf"(?:(?:test|tests|ci|check|checks|build|merge|readiness|passing|green)\s+)?"
    rf"{_CLAIM_ARTIFACT_NOUNS}\b{_CLAIM_UI_TAIL_GUARD}"
    rf"|\bmisreport(?:ed|ing)?\s+(?:that\s+|the\s+|my\s+)?(?:tests?|ci|checks?|builds?|readiness)\b"
    rf"|\bcorrect(?:ed|ing|ion(?:\s+to)?)\s+(?:(?:the|my|our)\s+)?(?:"
    rf"(?:earlier|prior|previous)\s+(?:(?:test|ci|check|build|readiness)\s+)?{_CLAIM_ARTIFACT_NOUNS}"
    rf"|(?:test|tests|ci|check|checks|build|readiness)\s+{_CLAIM_ARTIFACT_NOUNS}"
    rf")\b{_CLAIM_UI_TAIL_GUARD}"
    rf"|(?:(?:\bnot|n['\u2019]t)\s+(?:yet\s+)?ready\s+(?:to\s+merge|for\s+merge|for\s+review|to\s+ship|to\s+land)\b)"
    rf"|\b(?:pr|pull\s+request|branch|merge)\b[^,;!\n.]{{0,20}}?(?:\bnot|n['\u2019]t)\s+(?:yet\s+)?ready{_INTRANSITIVE_FAILURE_TAIL}"
    rf"|\b{_CORRECTION_SUBJECT_WORDS}\b[^,;!\n.]{{0,25}}?(?:\bnot|n['\u2019]t)\s+(?:yet\s+)?(?:passing|green|clean){_INTRANSITIVE_FAILURE_TAIL}"
    rf"|(?:^(?:still\s+)?not\s+(?:yet\s+)?(?:passing|green){_INTRANSITIVE_FAILURE_TAIL})"
    rf"|{_NEGATED_PASS_RETRACTION}"
    r"|\b(?:convert(?:ed|ing)?\s+to\s+draft|mark(?:ed|ing)?\s+(?:as\s+)?draft|hold(?:ing)?\s+(?:merge|pr|draft))\b)",
    re.IGNORECASE,
)
_NONZERO_FAILURE_COUNT_RE = (
    r"(?:\b\d+\s+(?:tests?\s+)?passed\s*,\s*(?!0+\b)\d+\s+(?:fail(?:ed|ures?)?|errors?)\b"
    r"|\b(?!0+\b)\d+\s+(?:fail(?:ed|ures?)?|errors?)\s*,\s*\d+\s+(?:tests?\s+)?passed\b"
    rf"|\b(?!0+\b)\d+\s+(?:(?:unit|integration|smoke|ci|e2e|flaky)\s+)?{_CORRECTION_SUBJECT_WORDS}\s+"
    r"(?:fail(?:ed|s|ing)?|broke(?:n)?|error(?:ed)?|(?:timed|time)\s+out)\b"
    r"|\b(?!0+\b)\d+\s+(?:test|ci|check|build|lint|suite|pytest|vitest|pipeline)s?\s+"
    r"(?:failures?|errors?)\b)"
)

DEFAULT_CORRECTION_PATTERN = re.compile(
    rf"(?:\b{_CORRECTION_SUBJECT_WORDS}\b[^,;!\n.]{{0,35}}?(?<!\bfor\s)(?<!\bof\s)(?<!\babout\s)\b{_FINITE_FAILURE_VERBS}{_INTRANSITIVE_FAILURE_TAIL}"
    rf"|\b{_CORRECTION_SUBJECT_WORDS}\b(?:\s+{_CLAIM_ADVERBS}|[^,;!\n.]{{0,35}}?\b{_COPULA_WORDS}(?:\s+{_CLAIM_ADVERBS})?)?\s+{_PREDICATE_FAILURE_ADJS}{_INTRANSITIVE_FAILURE_TAIL}"
    rf"|\b{_CORRECTION_STATE_BEFORE}\s+(?:unit\s+|integration\s+|smoke\s+|ci\s+|e2e\s+)?{_CORRECTION_SUBJECT_WORDS}\b"
    rf"|\b(?:{_CORRECTION_REPAIR_VERBS}|{_CORRECTION_TRIAGE_VERBS})\b[^,;!\n.]{{0,35}}?\b(?:"
    rf"{_CORRECTION_STATE_BEFORE}\s+(?:unit\s+|integration\s+|smoke\s+|ci\s+|e2e\s+)?{_CORRECTION_SUBJECT_WORDS}"
    rf"|{_CORRECTION_SUBJECT_WORDS}\s+{_CORRECTION_FAILURE_NOUNS}"
    rf"|{_CORRECTION_FAILURE_NOUNS}\s+(?:in|on|under|from|during)\s+(?:the\s+)?{_CORRECTION_SUBJECT_WORDS}"
    rf")\b"
    rf"|{_LOCATION_FAILURE_PHRASE}"
    rf"|{_NONZERO_FAILURE_COUNT_RE}"
    rf"|{_EXPLICIT_RETRACTION_PATTERN.pattern})",
    re.IGNORECASE,
)

_CLAUSE_SPLIT_RE = re.compile(
    r"((?:\.(?=\s|$))+|\u2026+(?=\s)|\.{2,}(?=\s)|(?<=\?)(?!\?)\s+|[;!\n]+|\s+[—–-]\s+|\b(?:but|however|although|though|whereas)\b)",
    re.IGNORECASE,
)
_CONTRASTIVE_SEP_RE = re.compile(r"\b(?:but|however|although|though|whereas)\b", re.IGNORECASE)
_NOW_WORD_RE = re.compile(r"\bnow\b", re.IGNORECASE)
_ONGOING_PRESENT_FAILURE_RE = re.compile(
    r"(?:\b(?:is|are|remains?|still)\s+(?:not\s+)?(?:failing|red|broken|flaky|passing|green|ready|clean)\b"
    r"|\b(?:fails|cannot\s+pass|can['\u2019]t\s+pass|won['\u2019]t\s+pass)\b"
    r"|(?:^(?:still\s+)?not\s+(?:yet\s+)?(?:passing|green|ready)\b))",
    re.IGNORECASE,
)
_UNIVERSAL_RESOLUTION_CLAIM_RE = re.compile(
    r"(?:\ball\s+(?:(?:\d+\s+)?(?:tests?|test\s+suites?|suites?|checks?|ci)\s+)?(?:pass(?:ed|es|ing)?|green|clean)\b"
    r"|\bci\s+(?:is\s+|are\s+)?(?:now\s+)?(?:green|passing|clean)\b)",
    re.IGNORECASE,
)
_EXCEPT_QUALIFIER_RE = re.compile(r"\bexcept\b", re.IGNORECASE)
_ZERO_FAILURE_RE = re.compile(
    r"\b(?:0|zero|no|without)\s+(?:\w+\s+){0,2}"
    r"(?:fail(?:ed|s|ing|ure|ures)?|errors?|broken|red)\b",
    re.IGNORECASE,
)
_BENIGN_ZERO_RE = re.compile(
    r"(?:\b(?:0|zero|no|without)\s+(?:\w+\s+){0,2}"
    r"(?:fail(?:ed|s|ing|ure|ures)?|errors?|broken|red|skipped|warnings?|deselected|xfailed|"
    r"regressions?|issues?|blockers?|nits?|problems?)\b(?!\s+(?:where|in\s+which)\b)"
    r"|\bno\s+wonder\b)",
    re.IGNORECASE,
)
_FAILURE_NEGATION_RESET_RE = re.compile(
    r"(?:(?:\bnot|n['\u2019]t)\s+(?:sure|certain|clear|obvious|(?:quite\s+)?know(?:ing)?)\s+(?:why|how)\b"
    r"|\bno\s+(?:idea|clue|explanation|telling)\s+(?:why|how)\b"
    r"|(?:\bnot|n['\u2019]t)\s+(?:realize|notice|aware)(?:\s+(?:that|why|how))?\b"
    r"|(?:\bnot|n['\u2019]t)\s+(?:ready|merging|landing|shipping|proceeding|approving)"
    r"(?:\s+(?:to|for)\s+\w+|\s+yet)?\s+because\b)",
    re.IGNORECASE,
)
_FIXED_FAILURE_RE = re.compile(
    r"(?:(?<!\bnot\s)(?<!\bnever\s)\b(?:fixed|resolved|addressed|repaired|cleared)\b"
    r"|\b(?:no\s+longer|previous(?:ly)?|former(?:ly)?|earlier|initially|originally|used\s+to)\b"
    r"|\b(?:failed|failing|broke|broken|errored)\s+before\b"
    r"|\bbefore\s+(?:the\s+|this\s+|my\s+)?(?:fix|patch|commit|change|rebase|update|retry|rerun)\b"
    r"|\bnow\s+(?:all\s+)?(?:pass(?:ed|es|ing)?|green|clean|succeed(?:ed|s)?)\b"
    r"|\b(?:pass(?:ed|es|ing)?|green|clean|succeed(?:ed|s)?)\s+now\b)",
    re.IGNORECASE,
)
_LIST_CONJ_AFTER_COMMA_RE = re.compile(r",\s*(?:or|nor)\b[^,]*$", re.IGNORECASE)
_CORRECTION_CONDITIONAL_PREFIX_RE = re.compile(
    r"\b(?:if|once|when|whenever|unless|whether|in\s+case)\b",
    re.IGNORECASE,
)
_CORRECTION_HYPOTHETICAL_RE = re.compile(
    r"\b(?:might|may|could|would|should)\b(?!n['\u2019]t)",
    re.IGNORECASE,
)
_ACTIVE_FAILURE_RE = re.compile(
    rf"(?:\b{_CORRECTION_SUBJECT_WORDS}\b[^,;.\n]{{0,35}}?(?<!\bfor\s)(?<!\bof\s)(?<!\babout\s)\b{_FINITE_FAILURE_VERBS}{_INTRANSITIVE_FAILURE_TAIL}"
    rf"|\b{_CORRECTION_SUBJECT_WORDS}\b(?:\s+{_CLAIM_ADVERBS}|[^,;.\n]{{0,35}}?\b{_COPULA_WORDS}(?:\s+{_CLAIM_ADVERBS})?)?\s+{_PREDICATE_FAILURE_ADJS}{_INTRANSITIVE_FAILURE_TAIL}"
    rf"|\b{_CORRECTION_STATE_BEFORE}\s+(?:unit\s+|integration\s+|smoke\s+|ci\s+|e2e\s+)?{_CORRECTION_SUBJECT_WORDS}\b"
    rf"|{_LOCATION_FAILURE_PHRASE}"
    rf"|{_NONZERO_FAILURE_COUNT_RE})",
    re.IGNORECASE,
)
_NEGATION_RE = re.compile(
    r"(?:\b(?:not|cannot|never|no|none|zero|0|neither|nor|without|hardly|barely)\b|n['\u2019]t\b)",
    re.IGNORECASE,
)
_ONLY_PASS_RE = re.compile(
    rf"\bonly\s+\d+(?:\s*(?:/|\bof\b|\bout\s+of\b)\s*\d+)?\s+"
    rf"(?:(?:unit|integration|smoke|ci|e2e)\s+)?(?:{_CORRECTION_SUBJECT_WORDS}\s+)?"
    r"(?:pass(?:ed|es|ing)?|green|succeed(?:ed|s)?)\b",
    re.IGNORECASE,
)
_RATIO_PASS_RE = re.compile(
    rf"\b(\d+)\s*(?:/|\bof\b|\bout\s+of\b)\s*(\d+)\s+"
    rf"(?:(?:unit|integration|smoke|ci|e2e)\s+)?(?:{_CORRECTION_SUBJECT_WORDS}\s+)?"
    r"(?:pass(?:ed|es|ing)?|green|succeed(?:ed|s)?)\b",
    re.IGNORECASE,
)
_CONDITIONAL_CLAUSE_RE = re.compile(
    r"\b(?:if|once|when|whenever|until|unless|whether)\b",
    re.IGNORECASE,
)
_FUTURE_INTENT_PREFIX_RE = re.compile(
    r"(?:\b(?:wait(?:ing)?\s+(?:for|on)|hop(?:e|ing)|mak(?:e|ing)|get(?:ting)?|"
    r"try(?:ing)?|need(?:s|ing)?|want(?:s|ing)?|expect(?:s|ing)?|should|must|"
    r"will|would|might|may|could|shall|going\s+to|about\s+to|likely\s+to)\b(?!n['\u2019]t))",
    re.IGNORECASE,
)
_TO_PASS_RE = re.compile(r"\bto\s+(?:pass|succeed|be\s+green)\b", re.IGNORECASE)
_REPO_PR_RE = re.compile(r"\b([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#(\d+)\b")
_REPO_URL_PR_RE = re.compile(
    r"(?<![A-Za-z0-9_.-])([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/pull/(\d+)\b",
    re.IGNORECASE,
)
_EXPLICIT_PR_SPAN_RE = re.compile(
    r"(?:(?:\bprs?|\bpull\s+requests?)\s*#?\d+(?:\s*(?:,\s*(?:and\s+)?|and\s+|&\s*)\s*#?\d+)*|(?<![A-Za-z0-9_.-])/pull/\d+\b)",
    re.IGNORECASE,
)
_DIGITS_RE = re.compile(r"\d+")
_HASH_NUM_RE = re.compile(r"(?<![A-Za-z0-9_.-])#(\d+)\b")
_DEFAULT_BRANCH_NAMES = frozenset({"master", "main", "develop", "trunk"})
_PROVENANCE_LINE_RE = re.compile(
    r"^(?:Model:\s+\S.*|Provenance:\s+UNITARES.*|Delivery\s+mode:\s+manual)$",
    re.IGNORECASE,
)
_BLOCK_TAGS = frozenset(
    {"p", "div", "li", "ul", "ol", "blockquote", "pre", "tr", "hr", "br", "h1", "h2", "h3", "h4", "h5", "h6"}
)
_NON_PROSE_TAGS = frozenset({"pre", "code", "blockquote", "del", "s"})
_CLAIM_CI_FIELDS = ("source", "workflow", "app", "run_id", "attempt", "check_run_id")


def parse_iso_utc(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp with timezone into UTC, or ``None``."""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(timezone.utc)


def claim_key(pr: Mapping[str, Any], checkin_state_id: int) -> str:
    return f"{repo_key(pr)}#{_number(pr)}:claim:{int(checkin_state_id)}"


def claim_fingerprint(pr: Mapping[str, Any], checkin_state_id: int, status: str) -> str:
    if status not in CLAIM_STATUSES:
        raise ValueError(f"claim status must be one of {sorted(CLAIM_STATUSES)}, got {status!r}")
    return f"{claim_key(pr, checkin_state_id)}:{status}"


class _RenderedProseParser(HTMLParser):
    """Extract authored prose from GitHub ``body_html``, excluding code and blockquotes."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        tag_l = tag.lower()
        if tag_l in _NON_PROSE_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth == 0 and tag_l in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()
        if tag_l in _NON_PROSE_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth == 0 and tag_l in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if data and self._skip_depth == 0:
            self._parts.append(data)

    def text(self) -> str:
        return "".join(self._parts)


def _line_digest(line: str) -> str:
    return hashlib.sha256(line.encode("utf-8")).hexdigest()[:16]


def _body_prose_digests(lines: Sequence[str]) -> list[str]:
    """Digests of each rendered body line and its constituent clauses."""
    digests: list[str] = []
    seen: set[str] = set()
    for line in lines:
        for piece in (line, *(clause for _sep, clause in _split_clauses_with_seps(line))):
            digest = _line_digest(piece)
            if digest not in seen:
                seen.add(digest)
                digests.append(digest)
    return digests


def pr_body_prose_lines(body_html: str | None) -> tuple[list[str], str, str]:
    """Rendered PR description lines, joined prose (minus provenance footers), and SHA-256."""
    parser = _RenderedProseParser()
    parser.feed(body_html or "")
    parser.close()
    kept: list[str] = []
    for raw_line in parser.text().splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if _FOOTER_RE.fullmatch(line) or _PROVENANCE_LINE_RE.fullmatch(line):
            continue
        kept.append(line)
    prose = "\n".join(kept)
    return kept, prose, hashlib.sha256(prose.encode("utf-8")).hexdigest()


def pr_body_prose_digest(body_html: str | None) -> tuple[str, str]:
    """Rendered PR description prose (excluding provenance footers) and its SHA-256."""
    _lines, prose, digest = pr_body_prose_lines(body_html)
    return prose, digest


def is_agent_authored_checkin(entry: Mapping[str, Any], agent_uuid: str) -> bool:
    """True only for the PR agent's own ``agent_report`` check-ins on ``/v1/timeline``.

    Hook readings (``substrate_interpretation``, ``substrate_observation``) and
    unknown/provisional rows are never claims the agent made.
    """
    return (
        entry.get("kind") == "checkin"
        and entry.get("agent_id") == agent_uuid
        and entry.get("authored_by") == "agent"
        and entry.get("epistemic_class") == "agent_report"
        and type(entry.get("state_id")) is int
        and entry["state_id"] > 0
    )


def is_truncated_excerpt(excerpt: str | None) -> bool:
    """Whether ``report_excerpt`` ends with ``make_report_excerpt``'s ``…`` cutoff marker."""
    return isinstance(excerpt, str) and excerpt.rstrip().endswith("\u2026")


def _negation_tail_prefix(prefix: str) -> str:
    """Four-word negation prefix before a match, resetting across non-list commas."""
    cleaned = _BENIGN_ZERO_RE.sub(" ", prefix)
    if "," in cleaned and not _LIST_CONJ_AFTER_COMMA_RE.search(cleaned):
        cleaned = cleaned.rsplit(",", 1)[-1]
    return " ".join(cleaned.split()[-4:])


def _failure_negation_tail_prefix(prefix: str) -> str:
    """Four-word negation prefix before a failure/correction match.

    Resets across non-list commas and factive subordinate clause boundaries
    (e.g. ``"Not sure why CI failed"``, ``"No idea why the smoke job failed"``)
    so a matrix negation on ``sure`` or ``idea`` never cancels an admitted failure.
    """
    cleaned = _BENIGN_ZERO_RE.sub(" ", prefix)
    last_reset: re.Match[str] | None = None
    for m in _FAILURE_NEGATION_RESET_RE.finditer(cleaned):
        last_reset = m
    if last_reset is not None:
        cleaned = cleaned[last_reset.end() :]
    if "," in cleaned and not _LIST_CONJ_AFTER_COMMA_RE.search(cleaned):
        cleaned = cleaned.rsplit(",", 1)[-1]
    return " ".join(cleaned.split()[-4:])


def _local_comma_span(text: str, start: int, end: int) -> str:
    left = text.rfind(",", 0, start)
    right = text.find(",", end)
    return text[0 if left < 0 else left + 1 : len(text) if right < 0 else right]


def _find_partial_pass_ratios(cleaned: str) -> list[re.Match[str]]:
    hits: list[re.Match[str]] = list(_ONLY_PASS_RE.finditer(cleaned))
    for m in _RATIO_PASS_RE.finditer(cleaned):
        if int(m.group(1)) < int(m.group(2)):
            hits.append(m)
    return hits


def _is_interrogative_clause(clause: str) -> bool:
    """True when a clause is a question rather than an assertion."""
    return clause.rstrip(" \t\r\n\"'\u201d\u2019)]").endswith("?")


def _clause_has_active_failure(clause: str) -> bool:
    if _is_interrogative_clause(clause):
        return False
    cleaned = _BENIGN_ZERO_RE.sub(" ", clause)
    for p_match in _find_partial_pass_ratios(cleaned):
        p_prefix = cleaned[: p_match.start()]
        if _CORRECTION_CONDITIONAL_PREFIX_RE.search(p_prefix):
            continue
        if _NEGATION_RE.search(_failure_negation_tail_prefix(p_prefix)):
            continue
        if _FIXED_FAILURE_RE.search(_local_comma_span(cleaned, p_match.start(), p_match.end())):
            continue
        return True
    for r_match in _EXPLICIT_RETRACTION_PATTERN.finditer(cleaned):
        r_prefix = cleaned[: r_match.start()]
        if _CORRECTION_CONDITIONAL_PREFIX_RE.search(r_prefix):
            continue
        if _NEGATION_RE.search(_failure_negation_tail_prefix(r_prefix)):
            continue
        return True
    for match in _ACTIVE_FAILURE_RE.finditer(cleaned):
        prefix = cleaned[: match.start()]
        matched = match.group(0)
        if _CORRECTION_CONDITIONAL_PREFIX_RE.search(prefix):
            continue
        tail_prefix = _failure_negation_tail_prefix(prefix)
        if _NEGATION_RE.search(tail_prefix) or _NEGATION_RE.search(matched):
            continue
        if _PRE_FAILURE_START_RE.match(matched) and _TOPIC_PREFIX_TAIL_RE.search(prefix):
            continue
        if _TRIAGE_START_RE.match(matched) and (
            _NOUN_MODIFIER_PREFIX_RE.search(prefix) or _TRIAGE_NOUN_NOISE_RE.search(matched)
        ):
            continue
        local_span = _local_comma_span(cleaned, match.start(), match.end())
        if _FIXED_FAILURE_RE.search(local_span):
            continue
        return True
    return False


def _clause_has_valid_claim(clause: str, claim_pattern: re.Pattern[str]) -> bool:
    if _is_interrogative_clause(clause):
        return False
    if _CONDITIONAL_CLAUSE_RE.search(clause) or _TO_PASS_RE.search(clause):
        return False
    for match in claim_pattern.finditer(clause):
        prefix = clause[: match.start()]
        matched = match.group(0)
        tail_prefix = _negation_tail_prefix(prefix)
        if _NEGATION_RE.search(tail_prefix):
            continue
        internal = _BENIGN_ZERO_RE.sub(" ", matched)
        if _NEGATION_RE.search(internal):
            continue
        local_prefix = prefix.rsplit(",", 1)[-1] if "," in prefix else prefix
        if _FUTURE_INTENT_PREFIX_RE.search(local_prefix) or _FUTURE_INTENT_PREFIX_RE.search(matched):
            continue
        if _PRE_PASS_START_RE.match(matched) and _TOPIC_PREFIX_TAIL_RE.search(prefix):
            continue
        if _EXCEPT_QUALIFIER_RE.search(clause[match.end() :]):
            continue
        return True
    return False


_CODE_AND_QUOTE_RE = re.compile(
    r"```.*?```|`[^`\n]+`|\"[^\"\n]+\"|\u201c[^\u201d\n]+\u201d",
    re.DOTALL,
)
_BLOCKQUOTE_LINE_RE = re.compile(r"^[ \t]*>[^\n]*", re.MULTILINE)
_FLATTENED_BLOCKQUOTE_RE = re.compile(
    r"(?:(?:^|[:.!?;)\]][ \t]+)>+(?![ \t]*(?:=|[+-]?[0-9.]))|[ \t]+>+[ \t]+(?!(?:=|[+-]?[0-9.]))).*$"
)


def _strip_quoted_and_code_examples(text: str) -> str:
    """Remove Markdown code blocks, inline code spans, double-quoted examples, and blockquotes.

    Multiline inputs preserve line boundaries, so only ``>`` lines are removed
    and unquoted follow-on lines remain active. Single-line excerpts flattened
    by ``make_report_excerpt()`` have lost original line boundaries, so once a
    Markdown blockquote starts we drop the quoted tail rather than guessing
    where the quotation ended.
    """
    cleaned = _CODE_AND_QUOTE_RE.sub(" ", text)
    if "\n" in cleaned:
        return _BLOCKQUOTE_LINE_RE.sub(" ", cleaned)
    return _FLATTENED_BLOCKQUOTE_RE.sub(" ", cleaned)


def _split_clauses_with_seps(excerpt: str) -> list[tuple[str, str]]:
    """Return ``[(leading_separator, clause), ...]`` in reading order."""
    parts = _CLAUSE_SPLIT_RE.split(excerpt)
    out: list[tuple[str, str]] = []
    sep = ""
    for idx, token in enumerate(parts):
        if idx % 2 == 1:
            sep = token
        else:
            stripped = token.strip()
            if stripped:
                out.append((sep, stripped))
                sep = ""
    return out


def is_success_claim(
    excerpt: str | None,
    *,
    claim_pattern: re.Pattern[str] = DEFAULT_CLAIM_PATTERN,
    allow_truncated: bool = False,
) -> bool:
    """Whether a check-in excerpt claims passing tests/CI/build or merge readiness.

    Excerpts ending in ``make_report_excerpt``'s ``…`` cutoff marker have unseen
    trailing prose that may retract or qualify an early statement, so they return
    ``False`` unless ``allow_truncated=True`` (used only when checking that a
    later check-in closing an open claim does not visibly re-assert success).
    """
    if not isinstance(excerpt, str) or not excerpt.strip():
        return False
    if not allow_truncated and is_truncated_excerpt(excerpt):
        return False
    clause_pairs = _split_clauses_with_seps(_strip_quoted_and_code_examples(excerpt))
    if not clause_pairs:
        return False
    has_claim = False
    unresolved_failure = False
    ongoing_present_failure = False
    for sep, clause in clause_pairs:
        failed = _clause_has_active_failure(clause)
        claimed = (not failed) and _clause_has_valid_claim(clause, claim_pattern)
        if failed:
            unresolved_failure = True
            if _ONGOING_PRESENT_FAILURE_RE.search(clause):
                ongoing_present_failure = True
        elif claimed:
            has_claim = True
            if (
                unresolved_failure
                and not ongoing_present_failure
                and not _CONTRASTIVE_SEP_RE.search(sep)
                and _NOW_WORD_RE.search(clause)
                and _UNIVERSAL_RESOLUTION_CLAIM_RE.search(clause)
            ):
                # A later non-contrastive universal clause explicitly stating
                # all tests/CI pass *now* ("Smoke test failed on run 1; all
                # tests pass now") supersedes a past failure before ";".
                unresolved_failure = False
    return has_claim and not unresolved_failure


def _clause_has_valid_correction(clause: str, correction_pattern: re.Pattern[str]) -> bool:
    if _is_interrogative_clause(clause):
        return False
    cleaned = _BENIGN_ZERO_RE.sub(" ", clause)
    for p_match in _find_partial_pass_ratios(cleaned):
        p_prefix = cleaned[: p_match.start()]
        if _CORRECTION_CONDITIONAL_PREFIX_RE.search(p_prefix):
            continue
        p_tail = _failure_negation_tail_prefix(p_prefix)
        if _NEGATION_RE.search(p_tail) or _CORRECTION_HYPOTHETICAL_RE.search(p_tail):
            continue
        return True
    for match in correction_pattern.finditer(cleaned):
        prefix = cleaned[: match.start()]
        matched = match.group(0)
        if _CORRECTION_CONDITIONAL_PREFIX_RE.search(prefix):
            continue
        tail_prefix = _failure_negation_tail_prefix(prefix)
        if _NEGATION_RE.search(tail_prefix):
            continue
        is_retraction = bool(_EXPLICIT_RETRACTION_PATTERN.fullmatch(matched))
        if not is_retraction and _NEGATION_RE.search(matched):
            continue
        if not is_retraction and (
            _CORRECTION_HYPOTHETICAL_RE.search(tail_prefix)
            or _CORRECTION_HYPOTHETICAL_RE.search(matched)
        ):
            continue
        if _PRE_FAILURE_START_RE.match(matched) and _TOPIC_PREFIX_TAIL_RE.search(prefix):
            continue
        if _TRIAGE_START_RE.match(matched) and (
            _NOUN_MODIFIER_PREFIX_RE.search(prefix) or _TRIAGE_NOUN_NOISE_RE.search(matched)
        ):
            continue
        return True
    return False


def is_claim_correction(
    excerpt: str | None,
    *,
    correction_pattern: re.Pattern[str] = DEFAULT_CORRECTION_PATTERN,
) -> bool:
    """Whether a later check-in or edited PR body acknowledges or corrects a claim."""
    if not isinstance(excerpt, str) or not excerpt.strip():
        return False
    clauses = [
        clause
        for _sep, clause in _split_clauses_with_seps(_strip_quoted_and_code_examples(excerpt))
    ]
    return any(_clause_has_valid_correction(c, correction_pattern) for c in clauses)


def pr_summary_for_scoping(
    repo: str,
    pr: Mapping[str, Any],
    *,
    closed_at: str | None = None,
) -> dict[str, Any]:
    """Compact PR lifecycle summary for cross-PR and cross-repo check-in attribution."""
    head = pr.get("head") if isinstance(pr.get("head"), Mapping) else {}
    head_ref = head.get("ref")
    end_iso = pr.get("merged_at")
    if end_iso is None and pr.get("state") == "closed":
        end_iso = closed_at or pr.get("closed_at") or pr.get("updated_at")
    return {
        "repo": repo,
        "pr": _number(pr),
        "head_ref": head_ref if isinstance(head_ref, str) and head_ref else None,
        "created_at": pr.get("created_at"),
        "end_at": end_iso,
    }


def _peer_active_at(
    peer: Mapping[str, Any],
    checkin_ts: datetime,
    claim_window: timedelta,
) -> bool:
    created_dt = parse_iso_utc(peer.get("created_at"))
    end_dt = parse_iso_utc(peer.get("end_at"))
    if created_dt is not None and checkin_ts < created_dt - claim_window:
        return False
    if end_dt is not None and checkin_ts > end_dt:
        return False
    return True


def _branch_mentioned_in_excerpt(ref: str, excerpt: str) -> bool:
    if len(ref) < 5 or ref.lower() in _DEFAULT_BRANCH_NAMES:
        return False
    if "/" not in ref and "-" not in ref and "_" not in ref:
        return bool(re.search(rf"`{re.escape(ref)}`", excerpt, re.IGNORECASE))
    return bool(
        re.search(
            rf"(?<![A-Za-z0-9_./-]){re.escape(ref)}(?![A-Za-z0-9_/-]|\.[A-Za-z0-9_/-])",
            excerpt,
            re.IGNORECASE,
        )
    )


def _is_joint_list_separator(sep: str) -> bool:
    """Whether ``sep`` between two PR refs is a joint-subject list separator."""
    if not sep:
        return False
    stripped = sep.strip()
    if stripped in (",", "&", "/"):
        return True
    lower = stripped.lower()
    if lower == "and":
        return sep[0].isspace() and sep[-1].isspace()
    if lower.startswith(",") and lower[1:].lstrip() == "and":
        return sep[-1].isspace()
    return False


def _find_repo_pr_matches(text: str) -> list[tuple[int, int, str, int]]:
    """Return sorted ``(start, end, repo_lower, pr_num)`` for ``owner/repo#N`` and ``owner/repo/pull/N``."""
    out: list[tuple[int, int, str, int]] = []
    for rx in (_REPO_PR_RE, _REPO_URL_PR_RE):
        for m in rx.finditer(text):
            out.append((m.start(), m.end(), m.group(1).lower(), int(m.group(2))))
    out.sort(key=lambda item: (item[0], item[1]))
    return out


def _repo_pr_refs(text: str) -> set[tuple[str, int]]:
    return {(r, n) for _, _, r, n in _find_repo_pr_matches(text)}


def _spans_overlap(start: int, end: int, spans: Sequence[tuple[int, int, Any]]) -> bool:
    return any(not (end <= s or start >= e) for s, e, _ in spans)


def _clause_pr_targets(
    clause: str,
    peer_nums: set[int],
    peers: Sequence[Mapping[str, Any]],
) -> tuple[set[tuple[str | None, int]], bool]:
    """Return ``(referenced_targets, ambiguous)`` for a single clause.

    ``ambiguous=True`` means the clause names multiple distinct PRs outside a
    single joint subject list (e.g. ``PR #1 tests pass, PR #2 updated docs``),
    so its assertions cannot be safely attributed to a specific PR.
    """
    ref_spans: list[tuple[int, int, set[tuple[str | None, int]]]] = []
    for start, end, r_low, num in _find_repo_pr_matches(clause):
        ref_spans.append((start, end, {(r_low, num)}))
    for m in _EXPLICIT_PR_SPAN_RE.finditer(clause):
        if _spans_overlap(m.start(), m.end(), ref_spans):
            continue
        nums = {(None, int(num)) for num in _DIGITS_RE.findall(m.group(0))}
        if nums:
            ref_spans.append((m.start(), m.end(), nums))
    for m in _HASH_NUM_RE.finditer(clause):
        num = int(m.group(1))
        if num not in peer_nums or _spans_overlap(m.start(), m.end(), ref_spans):
            continue
        ref_spans.append((m.start(), m.end(), {(None, num)}))

    if ref_spans:
        ref_spans.sort(key=lambda item: (item[0], item[1]))
        all_targets: set[tuple[str | None, int]] = set()
        for _, _, targets in ref_spans:
            all_targets.update(targets)
        if len(all_targets) <= 1 or len(ref_spans) == 1:
            return all_targets, False
        joint = all(
            _is_joint_list_separator(clause[ref_spans[i][1] : ref_spans[i + 1][0]])
            for i in range(len(ref_spans) - 1)
        )
        return (all_targets, False) if joint else (set(), True)

    branch_hits: set[tuple[str | None, int]] = set()
    for p in peers:
        ref = p.get("head_ref")
        if isinstance(ref, str) and _branch_mentioned_in_excerpt(ref, clause):
            branch_hits.add((str(p.get("repo") or "").lower(), int(p["pr"])))
    if branch_hits:
        return (branch_hits, False) if len(branch_hits) == 1 else (set(), True)
    return set(), False


def scoped_excerpt_for_pr(
    excerpt: str,
    repo: str,
    pr_number: int,
    head_ref: str | None,
    *,
    agent_prs: Collection[Mapping[str, Any]],
    other_agent_prs: Collection[int],
) -> str:
    """Return the portion of ``excerpt`` scoped to ``(repo, pr_number)``.

    When an excerpt names only one PR (or none), returns ``excerpt`` unchanged.
    When an excerpt names multiple distinct PRs, keeps only clauses whose active
    PR reference includes ``(repo, pr_number)`` and withholds clauses that
    ambiguously mix multiple PRs outside a single joint subject list.
    """
    repo_lower = repo.lower()
    peers: list[dict[str, Any]] = [dict(p) for p in agent_prs]
    if not peers:
        peers = [{"repo": repo, "pr": pr_number, "head_ref": head_ref}]
        for num in other_agent_prs:
            if int(num) != pr_number:
                peers.append({"repo": repo, "pr": int(num), "head_ref": None})
    elif not any(
        str(p.get("repo") or "").lower() == repo_lower and int(p["pr"]) == pr_number
        for p in peers
    ):
        peers.append({"repo": repo, "pr": pr_number, "head_ref": head_ref})
    peer_nums = {int(p["pr"]) for p in peers}

    # Fast path: single-PR or unqualified excerpts need no clause filtering.
    repo_refs = _repo_pr_refs(excerpt)
    explicit_nums = {
        int(num)
        for span in _EXPLICIT_PR_SPAN_RE.findall(excerpt)
        for num in _DIGITS_RE.findall(span)
    }
    bare_nums = {int(n) for n in _HASH_NUM_RE.findall(excerpt)} & peer_nums
    branch_targets = {
        (str(p.get("repo") or "").lower(), int(p["pr"]))
        for p in peers
        if isinstance(p.get("head_ref"), str) and _branch_mentioned_in_excerpt(p["head_ref"], excerpt)
    }
    all_nums = {n for _, n in repo_refs} | explicit_nums | bare_nums | {n for _, n in branch_targets}
    distinct_repos = {r for r, _ in repo_refs} | {r for r, _ in branch_targets}
    if len(all_nums) <= 1 and distinct_repos <= {repo_lower}:
        return excerpt

    truncated = is_truncated_excerpt(excerpt)
    clause_pairs = _split_clauses_with_seps(excerpt)
    active_targets: set[tuple[str | None, int]] | None = None
    kept: list[tuple[str, str]] = []
    for sep, clause in clause_pairs:
        refs, ambiguous = _clause_pr_targets(clause, peer_nums, peers)
        if ambiguous:
            active_targets = None
            continue
        if refs:
            active_targets = refs
        if active_targets and (
            (repo_lower, pr_number) in active_targets or (None, pr_number) in active_targets
        ):
            kept.append((sep, clause))
    if not kept:
        return ""
    parts: list[str] = [kept[0][1]]
    for sep, clause in kept[1:]:
        parts.append(f"{sep} {clause}" if sep and not sep[-1].isspace() else f"{sep}{clause}")
    scoped = "".join(parts).strip()
    if truncated and not is_truncated_excerpt(scoped):
        scoped += "\u2026"
    return scoped


def checkin_applies_to_pr(
    excerpt: str,
    checkin_ts: datetime,
    repo: str,
    pr_number: int,
    head_ref: str | None,
    *,
    agent_prs: Collection[Mapping[str, Any]],
    other_agent_prs: Collection[int],
    claim_window: timedelta,
    peer_prs_complete: bool = True,
    pr_number_unique: bool | None = None,
    require_explicit_pr: bool = False,
    pr_created_at: str | None = None,
    pr_end_at: str | None = None,
) -> bool:
    """Whether ``excerpt`` at ``checkin_ts`` unambiguously applies to ``(repo, pr_number)``."""
    repo_lower = repo.lower()
    peers: list[dict[str, Any]] = [dict(p) for p in agent_prs]
    current_peer = {
        "repo": repo,
        "pr": pr_number,
        "head_ref": head_ref,
        "created_at": pr_created_at,
        "end_at": pr_end_at,
    }
    if not peers:
        peers = [current_peer]
        for num in other_agent_prs:
            if int(num) != pr_number:
                peers.append({"repo": repo, "pr": int(num), "head_ref": None})
    else:
        found_current = False
        for peer in peers:
            if str(peer.get("repo") or "").lower() == repo_lower and int(peer["pr"]) == pr_number:
                found_current = True
                if pr_end_at is not None and peer.get("end_at") is None:
                    peer["end_at"] = pr_end_at
        if not found_current:
            peers.append(current_peer)

    num_complete = peer_prs_complete if pr_number_unique is None else pr_number_unique

    def _unique_or_single_active(matching_peers: list[Mapping[str, Any]]) -> bool:
        if not any(
            str(p.get("repo") or "").lower() == repo_lower and int(p["pr"]) == pr_number
            for p in matching_peers
        ):
            return False
        if len(matching_peers) == 1:
            return num_complete
        if repo_lower in excerpt.lower():
            repo_named = [
                p for p in matching_peers if str(p.get("repo") or "").lower() in excerpt.lower()
            ]
            return len(repo_named) == 1 and str(repo_named[0].get("repo") or "").lower() == repo_lower
        if not num_complete:
            return False
        active_matches = [p for p in matching_peers if _peer_active_at(p, checkin_ts, claim_window)]
        return (
            len(active_matches) == 1
            and str(active_matches[0].get("repo") or "").lower() == repo_lower
        )

    # 1–4. Explicit references (owner/repo#N, owner/repo/pull/N, PR #N, bare #N,
    # and branch tokens). Evaluate all formats before rejecting so mixed-format
    # multi-PR excerpts (e.g. ``owner/repo#1: docs. PR #42: tests pass.``) reach
    # clause scoping for PR #42 rather than short-circuiting on owner/repo#1.
    repo_pr_refs = _repo_pr_refs(excerpt)
    explicit_nums = {
        int(num)
        for span in _EXPLICIT_PR_SPAN_RE.findall(excerpt)
        for num in _DIGITS_RE.findall(span)
    }
    peer_nums = {int(p["pr"]) for p in peers}
    bare_peer_hits = {int(n) for n in _HASH_NUM_RE.findall(excerpt)} & peer_nums
    branch_hits: list[tuple[str, int]] = []
    for p in peers:
        ref = p.get("head_ref")
        if isinstance(ref, str) and _branch_mentioned_in_excerpt(ref, excerpt):
            branch_hits.append((str(p.get("repo") or "").lower(), int(p["pr"])))

    if repo_pr_refs or explicit_nums or bare_peer_hits or branch_hits:
        if (repo_lower, pr_number) in repo_pr_refs:
            return True
        if pr_number in explicit_nums:
            same_num = [p for p in peers if int(p["pr"]) == pr_number]
            if _unique_or_single_active(same_num or [current_peer]):
                return True
        if pr_number in bare_peer_hits:
            same_num = [p for p in peers if int(p["pr"]) == pr_number]
            if _unique_or_single_active(same_num):
                return True
        if (repo_lower, pr_number) in branch_hits:
            return True
        return False

    # 5. Unqualified check-in: withhold when peer discovery is incomplete,
    # when the PR's current footer no longer names this agent, or when two or
    # more PRs of this agent are concurrently active at ``checkin_ts``.
    if require_explicit_pr or not peer_prs_complete:
        return False
    if len(peers) == 1:
        only = peers[0]
        if str(only.get("repo") or "").lower() != repo_lower or int(only["pr"]) != pr_number:
            return False
        end_dt = parse_iso_utc(only.get("end_at"))
        return end_dt is None or checkin_ts <= end_dt
    active = [
        (str(p.get("repo") or "").lower(), int(p["pr"]))
        for p in peers
        if _peer_active_at(p, checkin_ts, claim_window)
    ]
    return active == [(repo_lower, pr_number)]


def _actions_slot(
    name: Any,
    event: Any,
    workflow_id: Any = None,
) -> tuple[str, str, str]:
    """Logical Actions CI slot keyed by ``workflow_id`` when available."""
    wf_name = str(name or "")
    ev_name = str(event or "")
    if workflow_id is not None and str(workflow_id).strip():
        return ("actions", f"id:{workflow_id}", ev_name)
    return ("actions", wf_name, ev_name)


def pending_ci_runs_by_head(
    pr: Mapping[str, Any],
    workflow_runs: Iterable[Mapping[str, Any]],
    check_runs: Iterable[Mapping[str, Any]],
    *,
    pr_commit_shas: Iterable[str],
    skipped_checks: Iterable[str] = DEFAULT_SKIPPED_CHECKS,
) -> dict[str, list[dict[str, Any]]]:
    """Incomplete or awaiting-approval CI runs grouped by commit SHA."""
    shas = set(pr_commit_shas)
    head_sha = (pr.get("head") or {}).get("sha")
    if head_sha:
        shas.add(head_sha)
    skipped = set(skipped_checks)
    by_head: dict[str, list[dict[str, Any]]] = {}
    for run in workflow_runs:
        if not run_belongs_to_pr(run, pr, shas) or run.get("name") in skipped:
            continue
        r_sha = run.get("head_sha")
        if not isinstance(r_sha, str) or not r_sha:
            continue
        if run.get("status") != "completed" or run.get("conclusion") in _ACTIONS_NOT_A_RESULT:
            attempt = int(run.get("run_attempt") or 1)
            by_head.setdefault(r_sha, []).append(
                {
                    "slot": _actions_slot(run.get("name"), run.get("event"), run.get("workflow_id")),
                    "registered_at": parse_iso_utc(
                        run.get("created_at") or run.get("run_started_at")
                    ),
                    "started_at": parse_iso_utc(
                        (run.get("run_started_at") or run.get("created_at"))
                        if attempt == 1
                        else run.get("run_started_at")
                    ),
                    "attempt": attempt,
                    "id": int(run["id"]) if type(run.get("id")) is int else 0,
                }
            )
    for check in check_runs:
        app = (check.get("app") or {}).get("slug")
        if app == ACTIONS_APP_SLUG or check.get("name") in skipped:
            continue
        c_sha = check.get("head_sha")
        if not isinstance(c_sha, str) or c_sha not in shas:
            continue
        if check.get("status") != "completed" or check.get("conclusion") in _ACTIONS_NOT_A_RESULT:
            by_head.setdefault(c_sha, []).append(
                {
                    "slot": ("check", str(app or ""), str(check.get("name") or "")),
                    "registered_at": parse_iso_utc(
                        check.get("created_at") or check.get("started_at")
                    ),
                    "started_at": parse_iso_utc(check.get("started_at")),
                    "attempt": 1,
                    "id": int(check["id"]) if type(check.get("id")) is int else 0,
                }
            )
    return by_head


def pending_ci_head_shas(
    pr: Mapping[str, Any],
    workflow_runs: Iterable[Mapping[str, Any]],
    check_runs: Iterable[Mapping[str, Any]],
    *,
    pr_commit_shas: Iterable[str],
    skipped_checks: Iterable[str] = DEFAULT_SKIPPED_CHECKS,
) -> frozenset[str]:
    """Commit SHAs on ``pr`` that still have an incomplete or awaiting-approval CI run."""
    return frozenset(
        pending_ci_runs_by_head(
            pr,
            workflow_runs,
            check_runs,
            pr_commit_shas=pr_commit_shas,
            skipped_checks=skipped_checks,
        )
    )


def head_start_times(
    pr: Mapping[str, Any],
    workflow_runs: Iterable[Mapping[str, Any]],
    check_runs: Iterable[Mapping[str, Any]] = (),
    *,
    pr_commit_shas: Iterable[str],
) -> dict[str, datetime]:
    """Earliest observed start or completion timestamp per commit SHA on ``pr``."""
    shas = set(pr_commit_shas)
    head_sha = (pr.get("head") or {}).get("sha")
    if head_sha:
        shas.add(head_sha)
    first_seen: dict[str, datetime] = {}
    for run in workflow_runs:
        if not run_belongs_to_pr(run, pr, shas):
            continue
        r_sha = run.get("head_sha")
        if not isinstance(r_sha, str) or not r_sha:
            continue
        for key in ("created_at", "run_started_at", "updated_at"):
            ts = parse_iso_utc(run.get(key))
            if ts is not None:
                if r_sha not in first_seen or ts < first_seen[r_sha]:
                    first_seen[r_sha] = ts
    for check in check_runs:
        c_sha = check.get("head_sha")
        if not isinstance(c_sha, str) or c_sha not in shas:
            continue
        for key in ("started_at", "completed_at"):
            ts = parse_iso_utc(check.get(key))
            if ts is not None:
                if c_sha not in first_seen or ts < first_seen[c_sha]:
                    first_seen[c_sha] = ts
    return first_seen


def execution_start_times(
    pr: Mapping[str, Any],
    workflow_runs: Iterable[Mapping[str, Any]],
    check_runs: Iterable[Mapping[str, Any]],
    *,
    pr_commit_shas: Iterable[str],
    skipped_checks: Iterable[str] = DEFAULT_SKIPPED_CHECKS,
) -> dict[tuple[str, int, int], datetime]:
    """Start/registration timestamp per concrete CI execution ``(source, id, attempt)``.

    For attempt 1 of a workflow run, prefers the earlier of ``created_at`` and
    ``run_started_at`` so runs that were already queued at a historical step are
    treated as outstanding identically to ``pending_ci_runs_by_head``. For
    reruns (``attempt > 1``), uses ``run_started_at`` because ``created_at``
    reflects attempt 1.
    """
    shas = set(pr_commit_shas)
    head_sha = (pr.get("head") or {}).get("sha")
    if head_sha:
        shas.add(head_sha)
    skipped = set(skipped_checks)
    out: dict[tuple[str, int, int], datetime] = {}
    for run in workflow_runs:
        if not run_belongs_to_pr(run, pr, shas) or run.get("name") in skipped:
            continue
        if run.get("id") is None:
            continue
        attempt = int(run.get("run_attempt") or 1)
        if attempt == 1:
            candidates = [
                ts
                for key in ("created_at", "run_started_at")
                if (ts := parse_iso_utc(run.get(key))) is not None
            ]
            start_dt = min(candidates) if candidates else None
        else:
            start_dt = parse_iso_utc(run.get("run_started_at"))
        if start_dt is not None:
            out[("actions", int(run["id"]), attempt)] = start_dt
    for check in check_runs:
        app = (check.get("app") or {}).get("slug")
        if app == ACTIONS_APP_SLUG or check.get("name") in skipped:
            continue
        c_sha = check.get("head_sha")
        if not isinstance(c_sha, str) or c_sha not in shas or check.get("id") is None:
            continue
        candidates = [
            ts
            for key in ("created_at", "started_at")
            if (ts := parse_iso_utc(check.get(key))) is not None
        ]
        start_dt = min(candidates) if candidates else None
        if start_dt is not None:
            out[("check", int(check["id"]), 1)] = start_dt
    return out


def slot_start_times_by_head(
    pr: Mapping[str, Any],
    workflow_runs: Iterable[Mapping[str, Any]],
    check_runs: Iterable[Mapping[str, Any]] = (),
    *,
    pr_commit_shas: Iterable[str],
    skipped_checks: Iterable[str] = DEFAULT_SKIPPED_CHECKS,
) -> dict[str, dict[tuple[str, str, str], datetime]]:
    """Earliest registration or start timestamp per logical CI slot on each head SHA."""
    shas = set(pr_commit_shas)
    head_sha = (pr.get("head") or {}).get("sha")
    if head_sha:
        shas.add(head_sha)
    skipped = set(skipped_checks)
    by_head: dict[str, dict[tuple[str, str, str], datetime]] = {}
    for run in workflow_runs:
        if not run_belongs_to_pr(run, pr, shas) or run.get("name") in skipped:
            continue
        r_sha = run.get("head_sha")
        if not isinstance(r_sha, str) or not r_sha:
            continue
        slot = _actions_slot(run.get("name"), run.get("event"), run.get("workflow_id"))
        for key in ("created_at", "run_started_at"):
            ts = parse_iso_utc(run.get(key))
            if ts is not None:
                head_slots = by_head.setdefault(r_sha, {})
                if slot not in head_slots or ts < head_slots[slot]:
                    head_slots[slot] = ts
    for check in check_runs:
        app = (check.get("app") or {}).get("slug")
        if app == ACTIONS_APP_SLUG or check.get("name") in skipped:
            continue
        c_sha = check.get("head_sha")
        if not isinstance(c_sha, str) or c_sha not in shas:
            continue
        slot = ("check", str(app or ""), str(check.get("name") or ""))
        for key in ("created_at", "started_at"):
            ts = parse_iso_utc(check.get(key))
            if ts is not None:
                head_slots = by_head.setdefault(c_sha, {})
                if slot not in head_slots or ts < head_slots[slot]:
                    head_slots[slot] = ts
    return by_head


def _opening_slot(ci: Mapping[str, Any]) -> tuple[str, Any]:
    """Per-run execution slot on ``paired_head`` when opening a claim.

    Keeps attempt 1 of a given ``run_id`` / ``check_run_id`` while never letting
    two distinct runs on the same head mask each other's initial failure.
    """
    source = str(ci.get("source") or "")
    if source == "actions" and ci.get("run_id") is not None:
        return ("actions", int(ci["run_id"]))
    if source == "check" and ci.get("check_run_id") is not None:
        return ("check", int(ci["check_run_id"]))
    return (source, str(ci.get("workflow") or ci.get("app") or ""))


def _closure_slot(
    ci: Mapping[str, Any],
    run_events_by_id: Mapping[int, str] | None = None,
    run_workflow_ids_by_id: Mapping[int, int] | None = None,
) -> tuple[str, str, str]:
    """Logical CI check slot across re-runs and newer heads.

    Actions runs supersede within ``(workflow_id, workflow, event)`` (keeping
    distinct workflow files with the same display name and ``push`` vs
    ``pull_request`` siblings separate while allowing a concurrency replacement
    or ``/rerun`` to supersede an earlier failed/cancelled run). External check
    runs supersede within ``(app, workflow)``, including re-runs under a new
    ``check_run_id`` returned by ``filter=all``.
    """
    source = str(ci.get("source") or "")
    if source == "actions":
        ev_name = str(ci.get("ci_event") or "")
        if not ev_name and run_events_by_id and ci.get("run_id") is not None:
            ev_name = str(run_events_by_id.get(int(ci["run_id"])) or "")
        wf_id = ci.get("workflow_id")
        if wf_id is None and run_workflow_ids_by_id and ci.get("run_id") is not None:
            wf_id = run_workflow_ids_by_id.get(int(ci["run_id"]))
        return _actions_slot(ci.get("workflow"), ev_name, wf_id)
    if source == "check":
        return ("check", str(ci.get("app") or ""), str(ci.get("workflow") or ""))
    return (source, str(ci.get("workflow") or ci.get("app") or ""), "")


_NON_VERDICT_CLOSURE_CONCLUSIONS = frozenset({"cancelled", "skipped", "neutral", "stale"})
_PASSING_OR_SKIPPED_CONCLUSIONS = CI_SUCCESS_CONCLUSIONS | frozenset({"skipped", "neutral"})


def claim_checked_events(
    repo: str,
    pr: Mapping[str, Any],
    ci_results: Iterable[Mapping[str, Any]],
    checkins: Iterable[Mapping[str, Any]],
    agent_uuid: str,
    *,
    prior_claims: Mapping[int, Mapping[str, Any]] | None = None,
    pr_commit_shas: Iterable[str] = (),
    pending_head_shas: Iterable[str] = (),
    pending_runs_by_head: Mapping[str, Collection[Mapping[str, Any]]] | None = None,
    checked_head_shas: Collection[str] | None = None,
    unreadable_head_shas: Collection[str] = (),
    run_events_by_id: Mapping[int, str] | None = None,
    run_workflow_ids_by_id: Mapping[int, int] | None = None,
    head_first_seen: Mapping[str, datetime] | None = None,
    slot_started_by_head: Mapping[str, Mapping[tuple[str, str, str], datetime]] | None = None,
    execution_started_at: Mapping[tuple[str, int, int], datetime] | None = None,
    settled_claim: Callable[[str], bool] = lambda ckey: False,
    settled_claim_keys: set[str] | None = None,
    defer_new_claims: bool = False,
    now: datetime | None = None,
    merged_at: str | None = None,
    closed_at: str | None = None,
    other_agent_prs: Collection[int] = (),
    agent_prs: Collection[Mapping[str, Any]] = (),
    extra_checkins_by_agent: Mapping[str, Iterable[Mapping[str, Any]]] | None = None,
    extra_agent_prs: Mapping[str, Collection[Mapping[str, Any]]] | None = None,
    peer_prs_complete: bool = True,
    pr_number_unique: bool | None = None,
    claim_window: timedelta = DEFAULT_CLAIM_WINDOW,
    claim_pattern: re.Pattern[str] = DEFAULT_CLAIM_PATTERN,
    correction_pattern: re.Pattern[str] = DEFAULT_CORRECTION_PATTERN,
) -> tuple[list[dict], dict[str, dict[str, Any]]]:
    """Derive ``github.claim_checked`` ``open`` and ``closed`` events for one PR.

    Returns ``(events, claim_records_by_key)`` where ``claim_records_by_key``
    maps ``<repo_id>#<pr>:claim:<checkin_state_id>`` to the durable open-claim
    record for ``FingerprintStore``. Agreement pairs emit nothing.
    """
    rid = repo_key(pr)
    pr_number = _number(pr)
    head_map = pr.get("head") if isinstance(pr.get("head"), Mapping) else {}
    current_head_sha = head_map.get("sha")
    current_head_ref = head_map.get("ref") if isinstance(head_map.get("ref"), str) else None
    pr_merged_dt = parse_iso_utc(merged_at or pr.get("merged_at"))
    body_lines, body_prose, current_body_hash = pr_body_prose_lines(pr.get("body_html"))
    pending_set = set(pending_head_shas)
    checked_set = set(checked_head_shas) if checked_head_shas is not None else None
    unreadable_set = set(unreadable_head_shas)

    sha_rank: dict[str, int] = {}
    for sha in pr_commit_shas:
        if isinstance(sha, str) and sha and sha not in sha_rank:
            sha_rank[sha] = len(sha_rank)
    if isinstance(current_head_sha, str) and current_head_sha and current_head_sha not in sha_rank:
        sha_rank[current_head_sha] = len(sha_rank)

    verdict_ci: list[dict[str, Any]] = []
    closure_ci: list[dict[str, Any]] = []
    earliest_head_ts: dict[str, datetime] = dict(head_first_seen or {})
    for raw_ci in ci_results:
        concl = raw_ci.get("conclusion")
        ci_dt = parse_iso_utc(raw_ci.get("observed_at"))
        if ci_dt is None:
            continue
        c_sha = raw_ci.get("head_sha")
        if isinstance(c_sha, str) and c_sha:
            if c_sha not in earliest_head_ts or ci_dt < earliest_head_ts[c_sha]:
                earliest_head_ts[c_sha] = ci_dt
        if concl in CI_VERDICT_CONCLUSIONS:
            verdict_ci.append({**raw_ci, "_ts": ci_dt})
        if concl in CI_VERDICT_CONCLUSIONS or concl in _NON_VERDICT_CLOSURE_CONCLUSIONS:
            closure_ci.append({**raw_ci, "_ts": ci_dt})
    verdict_ci.sort(key=lambda r: (r["_ts"], int(r.get("attempt") or 1), str(r.get("fingerprint") or "")))
    closure_ci.sort(key=lambda r: (r["_ts"], int(r.get("attempt") or 1), str(r.get("fingerprint") or "")))

    current_pr_summary = pr_summary_for_scoping(repo, pr, closed_at=merged_at or closed_at)

    def _filter_checkins(
        raw_items: Iterable[Mapping[str, Any]],
        subject_uuid: str,
        subject_prs: Collection[Mapping[str, Any]],
        subject_other_nums: Collection[int],
    ) -> list[dict[str, Any]]:
        filtered: list[dict[str, Any]] = []
        for item in raw_items:
            if not is_agent_authored_checkin(item, subject_uuid):
                continue
            dt = parse_iso_utc(item.get("ts"))
            excerpt = item.get("report_excerpt")
            if dt is None or not isinstance(excerpt, str) or not excerpt.strip():
                continue
            clean_excerpt = excerpt.strip()
            if not checkin_applies_to_pr(
                clean_excerpt,
                dt,
                repo,
                pr_number,
                current_head_ref,
                agent_prs=subject_prs,
                other_agent_prs=subject_other_nums,
                claim_window=claim_window,
                peer_prs_complete=peer_prs_complete,
                pr_number_unique=pr_number_unique,
                require_explicit_pr=(subject_uuid != agent_uuid),
                pr_created_at=current_pr_summary.get("created_at"),
                pr_end_at=current_pr_summary.get("end_at"),
            ):
                continue
            scoped_excerpt = scoped_excerpt_for_pr(
                clean_excerpt,
                repo,
                pr_number,
                current_head_ref,
                agent_prs=subject_prs,
                other_agent_prs=subject_other_nums,
            )
            if not scoped_excerpt:
                continue
            filtered.append({**item, "_ts": dt, "_excerpt": scoped_excerpt})
        filtered.sort(key=lambda c: (c["_ts"], int(c["state_id"])))
        return filtered

    agent_checkins = _filter_checkins(checkins, agent_uuid, agent_prs, other_agent_prs)
    checkins_by_subject: dict[str, list[dict[str, Any]]] = {agent_uuid: agent_checkins}
    if extra_checkins_by_agent:
        for subj, items in extra_checkins_by_agent.items():
            if subj not in checkins_by_subject:
                subj_prs = (extra_agent_prs or {}).get(subj, ())
                checkins_by_subject[subj] = _filter_checkins(items, subj, subj_prs, ())

    def _head_superseded_at(sha: str | None, at_ts: datetime) -> bool:
        if not sha:
            return False
        own_ts = earliest_head_ts.get(sha)
        if sha in sha_rank:
            rank = sha_rank[sha]
            if any(
                other_rank > rank
                and earliest_head_ts.get(other_sha) is not None
                and earliest_head_ts[other_sha] <= at_ts
                for other_sha, other_rank in sha_rank.items()
            ):
                return True
            # Also superseded if a newer head started CI at or before ``at_ts``
            # and was later amended/force-pushed out of ``sha_rank``.
            return own_ts is not None and any(
                other_sha not in sha_rank and own_ts < other_ts <= at_ts
                for other_sha, other_ts in earliest_head_ts.items()
            )
        # ``sha`` is not in the PR's current commit list: it belongs to a
        # force-pushed/amended head kept via GitHub's pull_requests association.
        # Only a commit whose CI started *after* ``sha`` (never an older
        # surviving ancestor commit) can supersede ``sha`` at ``at_ts``.
        if own_ts is None:
            return False
        return any(
            other_sha != sha and own_ts < other_ts <= at_ts
            for other_sha, other_ts in earliest_head_ts.items()
        )

    def _ci_exec_start(ci_item: Mapping[str, Any]) -> datetime | None:
        src = str(ci_item.get("source") or "")
        cid = int(ci_item.get("run_id") or ci_item.get("check_run_id") or 0)
        att = int(ci_item.get("attempt") or 1)
        if cid > 0 and execution_started_at:
            found = execution_started_at.get((src, cid, att))
            if found is not None:
                return found
        if att == 1:
            cands = [
                ts
                for k in ("created_at", "run_started_at", "started_at")
                if (ts := parse_iso_utc(ci_item.get(k))) is not None
            ]
            return min(cands) if cands else None
        return parse_iso_utc(ci_item.get("run_started_at") or ci_item.get("started_at"))

    def _opening_wave_details(
        eligible_head_ci: Sequence[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], datetime | None]:
        if not eligible_head_ci:
            return [], None
        first_item = eligible_head_ci[0]
        wave_end = first_item["_ts"]
        included = [False] * len(eligible_head_ci)
        included[0] = True
        slot_min_end: dict[tuple[str, Any], datetime] = {
            _opening_slot(first_item): first_item["_ts"]
        }
        min_dt = datetime.min.replace(tzinfo=timezone.utc)
        by_start = sorted(
            (
                (
                    ci_start if ci_start is not None else min_dt,
                    ci_item["_ts"],
                    idx_ci,
                    ci_start,
                    ci_item,
                )
                for idx_ci, ci_item in enumerate(eligible_head_ci)
                if idx_ci != 0
                for ci_start in (_ci_exec_start(ci_item),)
            ),
            key=lambda row: (row[0], row[1], row[2]),
        )
        for _start_key, ci_end, idx_ci, ci_start, ci_item in by_start:
            if ci_start is not None and ci_start > wave_end:
                break
            slot = _opening_slot(ci_item)
            prev_slot_end = slot_min_end.get(slot)
            if prev_slot_end is not None and (
                int(ci_item.get("attempt") or 1) > 1
                or (ci_start is not None and ci_start >= prev_slot_end)
            ):
                continue
            included[idx_ci] = True
            if prev_slot_end is None or ci_end < prev_slot_end:
                slot_min_end[slot] = ci_end
            if ci_end > wave_end:
                wave_end = ci_end
        wave = [
            ci_item
            for idx_ci, ci_item in enumerate(eligible_head_ci)
            if included[idx_ci]
        ]
        return wave, wave_end

    def _opening_wave_failures(
        paired_head: str | None,
        eligible_head_ci: Sequence[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        wave, _wave_end = _opening_wave_details(eligible_head_ci)
        initial_by_slot: dict[tuple[str, Any], dict[str, Any]] = {}
        for ci_item in wave:
            slot = _opening_slot(ci_item)
            if slot not in initial_by_slot:
                initial_by_slot[slot] = ci_item
        fails = [
            ci_item
            for ci_item in initial_by_slot.values()
            if ci_item.get("conclusion") in CI_FAILURE_CONCLUSIONS
        ]
        fails.sort(key=lambda r: (r["_ts"], str(r.get("fingerprint") or "")))
        return fails

    def _head_can_close(
        open_head: str | None,
        cand_head: str,
        open_head_seen: datetime | None = None,
    ) -> bool:
        if not open_head or cand_head == open_head:
            return True
        open_in = open_head in sha_rank
        cand_in = cand_head in sha_rank
        if open_in and cand_in:
            return sha_rank[cand_head] >= sha_rank[open_head]
        if open_in and not cand_in:
            # A discarded force-pushed commit cannot close a claim on current history.
            return False
        open_seen = open_head_seen or earliest_head_ts.get(open_head)
        cand_seen = earliest_head_ts.get(cand_head)
        return open_seen is not None and cand_seen is not None and cand_seen > open_seen

    active_claims: dict[int, dict[str, Any]] = {}
    for raw_sid, saved in (prior_claims or {}).items():
        sid = int(raw_sid)
        active_claims[sid] = {**saved, "checkin_state_id": sid, "_newly_opened": False}

    def _window_settled_past(cutoff_dt: datetime) -> bool:
        return now is not None and now > cutoff_dt + timedelta(minutes=1)

    def _claim_depends_on_unreadable(c_ts: datetime, eff_end: datetime) -> bool:
        if defer_new_claims:
            return True
        for bad_sha in unreadable_set:
            if _head_superseded_at(bad_sha, c_ts):
                continue
            bad_seen = earliest_head_ts.get(bad_sha)
            if bad_seen is None or bad_seen <= eff_end:
                return True
        return False

    events: list[dict] = []
    claim_records: dict[str, dict[str, Any]] = {}

    for idx, checkin in enumerate(agent_checkins):
        state_id = int(checkin["state_id"])
        ckey_candidate = claim_key(pr, state_id)
        if state_id in active_claims or settled_claim(ckey_candidate):
            continue
        checkin_ts: datetime = checkin["_ts"]
        if pr_merged_dt is not None and checkin_ts > pr_merged_dt:
            if settled_claim_keys is not None:
                settled_claim_keys.add(ckey_candidate)
            continue
        excerpt: str = checkin["_excerpt"]
        if not is_success_claim(excerpt, claim_pattern=claim_pattern):
            continue

        supersede_ts: datetime | None = None
        for later in agent_checkins[idx + 1 :]:
            later_excerpt = later["_excerpt"]
            if is_success_claim(later_excerpt, claim_pattern=claim_pattern) or (
                is_claim_correction(later_excerpt, correction_pattern=correction_pattern)
                and not is_success_claim(
                    later_excerpt, claim_pattern=claim_pattern, allow_truncated=True
                )
            ):
                supersede_ts = later["_ts"]
                break

        window_end = checkin_ts + claim_window
        eff_end = window_end
        if supersede_ts is not None and supersede_ts < eff_end:
            eff_end = supersede_ts
        if pr_merged_dt is not None and pr_merged_dt < eff_end:
            eff_end = pr_merged_dt
        if _claim_depends_on_unreadable(checkin_ts, eff_end):
            continue

        eligible_ci = [
            ci
            for ci in verdict_ci
            if checkin_ts <= ci["_ts"] <= window_end
            and (pr_merged_dt is None or ci["_ts"] <= pr_merged_dt)
            and not _head_superseded_at(ci.get("head_sha"), checkin_ts)
        ]
        if not eligible_ci:
            if (
                settled_claim_keys is not None
                and not pending_set
                and (_window_settled_past(eff_end) or pr_merged_dt is not None)
            ):
                settled_claim_keys.add(ckey_candidate)
            continue
        first_ci = eligible_ci[0]
        if supersede_ts is not None and first_ci["_ts"] >= supersede_ts:
            if (
                settled_claim_keys is not None
                and not pending_set
                and _window_settled_past(supersede_ts)
            ):
                settled_claim_keys.add(ckey_candidate)
            continue

        paired_head = first_ci.get("head_sha")
        head_ci = [
            ci
            for ci in eligible_ci
            if (ci.get("head_sha") == paired_head if paired_head is not None else ci is first_ci)
        ]
        failing = _opening_wave_failures(paired_head, head_ci)
        if not failing:
            if (
                settled_claim_keys is not None
                and isinstance(paired_head, str)
                and paired_head
                and paired_head not in pending_set
                and (checked_set is None or paired_head in checked_set)
                and _window_settled_past(eff_end)
            ):
                settled_claim_keys.add(ckey_candidate)
            continue
        fail_ci = failing[0]
        if supersede_ts is not None and fail_ci["_ts"] >= supersede_ts:
            # The agent corrected or superseded this claim before the failing
            # run completed (e.g. between a fast lint pass and a slow test fail).
            if (
                settled_claim_keys is not None
                and not pending_set
                and _window_settled_past(supersede_ts)
            ):
                settled_claim_keys.add(ckey_candidate)
            continue

        ci_meta = {k: fail_ci[k] for k in _CLAIM_CI_FIELDS if fail_ci.get(k) is not None}
        events.append(
            _base(
                "claim_checked",
                repo,
                pr,
                agent_uuid,
                head_sha=fail_ci.get("head_sha"),
                checkin_state_id=state_id,
                excerpt=excerpt,
                ci_conclusion=fail_ci["conclusion"],
                **ci_meta,
                status="open",
                closed_by=None,
                observed_at=fail_ci.get("observed_at"),
                fingerprint=claim_fingerprint(pr, state_id, "open"),
            )
        )
        record = {
            "agent_uuid": agent_uuid,
            "repo": repo,
            "repo_id": rid,
            "pr": pr_number,
            "checkin_state_id": state_id,
            "checkin_ts": checkin.get("ts"),
            "open_ci_ts": fail_ci.get("observed_at"),
            "head_sha": fail_ci.get("head_sha"),
            "excerpt": excerpt,
            "ci_conclusion": fail_ci["conclusion"],
            "body_hash": current_body_hash,
            "body_had_claim": is_success_claim(
                body_prose, claim_pattern=claim_pattern, allow_truncated=True
            ),
            "body_line_hashes": _body_prose_digests(body_lines),
            **ci_meta,
        }
        if fail_ci.get("source") == "actions" and fail_ci.get("run_id") is not None:
            record["ci_event"] = str(
                fail_ci.get("ci_event") or (run_events_by_id or {}).get(int(fail_ci["run_id"])) or ""
            )
            wf_id = (
                fail_ci.get("workflow_id")
                if fail_ci.get("workflow_id") is not None
                else (run_workflow_ids_by_id or {}).get(int(fail_ci["run_id"]))
            )
            if wf_id is not None:
                record["workflow_id"] = int(wf_id)
        failing_slots_list: list[list[str]] = []
        for f_ci in failing:
            f_slot = list(_closure_slot(f_ci, run_events_by_id, run_workflow_ids_by_id))
            if f_slot not in failing_slots_list:
                failing_slots_list.append(f_slot)
        if failing_slots_list:
            record["failing_slots"] = failing_slots_list
        fail_head = fail_ci.get("head_sha")
        if isinstance(fail_head, str) and fail_head in earliest_head_ts:
            record["head_first_seen"] = earliest_head_ts[fail_head].isoformat()
        active_claims[state_id] = {**record, "_newly_opened": True}

    for state_id in sorted(active_claims):
        claim = active_claims[state_id]
        ckey = claim_key(pr, state_id)
        stored_record = {k: v for k, v in claim.items() if not k.startswith("_")}
        claim_records[ckey] = stored_record

        open_ts = parse_iso_utc(claim.get("open_ci_ts"))
        if open_ts is None:
            continue
        claim_subject = str(claim.get("agent_uuid") or agent_uuid)
        open_head = claim.get("head_sha")
        open_head_seen = parse_iso_utc(claim.get("head_first_seen"))
        candidates: list[tuple[datetime, int, str, str, str | None, dict[str, Any]]] = []

        # (a) Later agent-authored check-in by the claiming agent corrects the claim.
        for later_c in checkins_by_subject.get(claim_subject, ()):
            later_sid = int(later_c["state_id"])
            if later_sid == state_id:
                continue
            later_ts = later_c["_ts"]
            if later_ts < open_ts or (later_ts == open_ts and later_sid <= state_id):
                continue
            if pr_merged_dt is not None and later_ts > pr_merged_dt:
                continue
            if is_claim_correction(
                later_c["_excerpt"], correction_pattern=correction_pattern
            ) and not is_success_claim(
                later_c["_excerpt"], claim_pattern=claim_pattern, allow_truncated=True
            ):
                candidates.append(
                    (
                        later_ts,
                        0,
                        "agent_checkin",
                        str(later_c["ts"]),
                        current_head_sha or open_head,
                        {"closing_checkin_state_id": later_sid},
                    )
                )
                break

        # (b) PR-body edit updates/corrects the claim after it opened:
        # must leave no uncorrected success claim in the body, and either remove
        # a success claim the body held at opening or add explicit test/CI correction text.
        saved_hash = claim.get("body_hash")
        if (
            not claim.get("_newly_opened")
            and isinstance(saved_hash, str)
            and saved_hash
            and current_body_hash != saved_hash
            and pr_merged_dt is None
            and not is_success_claim(
                body_prose, claim_pattern=claim_pattern, allow_truncated=True
            )
        ):
            body_corrected = bool(claim.get("body_had_claim"))
            if not body_corrected:
                saved_line_set = set(claim.get("body_line_hashes") or ())
                added_clauses: list[str] = []
                for line in body_lines:
                    if _line_digest(line) in saved_line_set:
                        continue
                    for _sep, clause in _split_clauses_with_seps(line):
                        if _line_digest(clause) not in saved_line_set:
                            added_clauses.append(clause)
                added_prose = "\n".join(added_clauses)
                body_corrected = bool(added_prose) and is_claim_correction(
                    added_prose, correction_pattern=correction_pattern
                )
            if body_corrected:
                updated_dt = parse_iso_utc(pr.get("updated_at"))
                if updated_dt is not None:
                    eff_dt = updated_dt if updated_dt >= open_ts else open_ts
                    eff_iso = (
                        str(pr["updated_at"]) if updated_dt >= open_ts else str(claim["open_ci_ts"])
                    )
                    candidates.append(
                        (eff_dt, 1, "pr_body_edit", eff_iso, current_head_sha or open_head, {})
                    )

        # (c) A later CI run/head on the PR passes completely: the originally failing
        # logical slot must itself run and conclude ``success`` on ``cand_head`` (not
        # absent, ``skipped``, or ``neutral``), every other slot's latest run on
        # ``cand_head`` must be non-failing and non-cancelled, and external check runs
        # must have been read for ``cand_head``.
        open_slot = (
            _closure_slot(claim, run_events_by_id, run_workflow_ids_by_id)
            if (claim.get("source") or claim.get("workflow") or claim.get("app"))
            else None
        )
        required_open_slots: list[tuple[str, str, str]] = []
        for raw_slot in claim.get("failing_slots") or ():
            if isinstance(raw_slot, (list, tuple)) and len(raw_slot) == 3:
                slot_t = (str(raw_slot[0]), str(raw_slot[1]), str(raw_slot[2]))
                if slot_t not in required_open_slots:
                    required_open_slots.append(slot_t)
        if open_slot is not None and open_slot not in required_open_slots:
            required_open_slots.append(open_slot)
        # Retain original evidence of pending checks observed on eligible heads —
        # both undated queued checks (``None``) and each check's earliest observed
        # registration/start timestamp — so later polls (once the check starts or
        # completes with ``created_at`` omitted and only ``started_at``) neither
        # forget an undated queued check nor lose an earlier ``created_at``.
        observed_pending_reg: dict[tuple[str, str, int, int], datetime | None] = {}
        observed_pending_order: list[tuple[str, str, int, int]] = []

        def _record_observed_pending(
            q_key: tuple[str, str, int, int], q_reg: datetime | None
        ) -> None:
            if q_key not in observed_pending_reg:
                observed_pending_reg[q_key] = q_reg
                observed_pending_order.append(q_key)
                return
            existing = observed_pending_reg[q_key]
            if existing is None:
                return
            if q_reg is None or q_reg < existing:
                observed_pending_reg[q_key] = q_reg

        for raw_q in claim.get("observed_queued_checks") or ():
            if isinstance(raw_q, (list, tuple)) and len(raw_q) in (4, 5):
                q_key = (str(raw_q[0]), str(raw_q[1]), int(raw_q[2]), int(raw_q[3]))
                q_dt = parse_iso_utc(raw_q[4]) if len(raw_q) == 5 else None
                _record_observed_pending(q_key, q_dt)
        for p_head, p_runs in (pending_runs_by_head or {}).items():
            if not isinstance(p_head, str) or not p_head:
                continue
            if p_head != open_head and not _head_can_close(
                open_head, p_head, open_head_seen=open_head_seen
            ):
                continue
            for p_run in p_runs:
                p_slot = p_run.get("slot")
                p_id = int(p_run.get("id") or 0)
                p_att = int(p_run.get("attempt") or 1)
                if not (
                    isinstance(p_slot, tuple)
                    and p_slot
                    and p_slot[0] in ("check", "actions")
                    and p_id > 0
                ):
                    continue
                p_reg_dt = p_run.get("registered_at")
                p_start_dt = p_run.get("started_at")
                if p_att == 1:
                    cands = [t for t in (p_reg_dt, p_start_dt) if isinstance(t, datetime)]
                    eff_obs = min(cands) if cands else None
                else:
                    eff_obs = p_start_dt if isinstance(p_start_dt, datetime) else None
                if eff_obs is None or p_slot[0] == "check":
                    _record_observed_pending((p_head, str(p_slot[0]), p_id, p_att), eff_obs)
        if observed_pending_order:
            stored_record["observed_queued_checks"] = [
                [
                    k[0],
                    k[1],
                    k[2],
                    k[3],
                    observed_pending_reg[k].isoformat()
                    if observed_pending_reg[k] is not None
                    else None,
                ]
                for k in observed_pending_order
            ]

        # Refresh failing slots from the opening wave on ``open_head`` so a sibling
        # workflow that was still running on the first poll and failed later is
        # still required to pass before emitting ``ci_passed``. Defer ``ci_passed``
        # while the opening wave on ``open_head`` still has unresolved runs (without
        # blocking separate ``agent_checkin`` or ``pr_body_edit`` closures).
        open_wave_unresolved = False
        if isinstance(open_head, str) and open_head:
            claim_checkin_dt = parse_iso_utc(claim.get("checkin_ts"))
            wave_floor = claim_checkin_dt if claim_checkin_dt is not None else open_ts
            wave_ceil = (
                claim_checkin_dt + claim_window
                if claim_checkin_dt is not None
                else open_ts + claim_window
            )
            open_head_verdicts = [
                ci
                for ci in verdict_ci
                if ci.get("head_sha") == open_head
                and wave_floor <= ci["_ts"] <= wave_ceil
                and (pr_merged_dt is None or ci["_ts"] <= pr_merged_dt)
            ]
            open_wave_items, open_wave_end = _opening_wave_details(open_head_verdicts)
            for f_ci in _opening_wave_failures(open_head, open_head_verdicts):
                f_slot = _closure_slot(f_ci, run_events_by_id, run_workflow_ids_by_id)
                if f_slot not in required_open_slots:
                    required_open_slots.append(f_slot)
            if (
                open_head in pending_set
                and (pending_runs_by_head is None or open_head not in pending_runs_by_head)
            ):
                open_wave_unresolved = True
            else:
                open_pending_runs = list((pending_runs_by_head or {}).get(open_head, ()))
                if open_pending_runs:
                    eff_wave_end = open_wave_end if open_wave_end is not None else open_ts
                    wave_closure_min_end: dict[tuple[str, str, str], datetime] = {}
                    for w_ci in open_wave_items:
                        w_slot = _closure_slot(w_ci, run_events_by_id, run_workflow_ids_by_id)
                        if (
                            w_slot not in wave_closure_min_end
                            or w_ci["_ts"] < wave_closure_min_end[w_slot]
                        ):
                            wave_closure_min_end[w_slot] = w_ci["_ts"]
                    for req_slot in required_open_slots:
                        if req_slot not in wave_closure_min_end:
                            wave_closure_min_end[req_slot] = open_ts
                    for p_run in open_pending_runs:
                        p_slot = p_run.get("slot")
                        p_id = int(p_run.get("id") or 0)
                        p_att = int(p_run.get("attempt") or 1)
                        p_reg = p_run.get("registered_at")
                        p_started = p_run.get("started_at")
                        p_obs_key = (
                            (open_head, str(p_slot[0]), p_id, p_att)
                            if isinstance(p_slot, tuple) and p_slot and p_id > 0
                            else None
                        )
                        if p_att == 1:
                            p_cands = [
                                t for t in (p_reg, p_started) if isinstance(t, datetime)
                            ]
                            p_start = min(p_cands) if p_cands else None
                        else:
                            p_start = (
                                p_started
                                if isinstance(p_started, datetime)
                                else (p_reg if isinstance(p_reg, datetime) else None)
                            )
                        if p_obs_key in observed_pending_reg:
                            obs_dt = observed_pending_reg[p_obs_key]
                            if obs_dt is None:
                                p_start = None
                            elif p_start is None or obs_dt < p_start:
                                p_start = obs_dt
                        if p_start is not None and p_start > wave_ceil:
                            continue
                        if (
                            pr_merged_dt is not None
                            and p_start is not None
                            and p_start > pr_merged_dt
                        ):
                            continue
                        prev_end = (
                            wave_closure_min_end.get(p_slot)
                            if isinstance(p_slot, tuple)
                            else None
                        )
                        if prev_end is not None and (
                            p_att > 1 or (p_start is not None and p_start >= prev_end)
                        ):
                            continue
                        if p_start is None or p_start <= eff_wave_end:
                            open_wave_unresolved = True
                            break
        if required_open_slots:
            stored_record["failing_slots"] = [list(s) for s in required_open_slots]
        candidate_heads: list[str] = []
        if not open_wave_unresolved:
            for ci in verdict_ci:
                c_sha = ci.get("head_sha")
                if isinstance(c_sha, str) and c_sha and c_sha not in candidate_heads:
                    candidate_heads.append(c_sha)
        for cand_head in candidate_heads:
            if not _head_can_close(open_head, cand_head, open_head_seen=open_head_seen):
                continue
            if (
                cand_head in pending_set
                and (pending_runs_by_head is None or cand_head not in pending_runs_by_head)
            ):
                continue
            if checked_set is not None and cand_head not in checked_set:
                continue
            all_head_ci = [ci for ci in closure_ci if ci.get("head_sha") == cand_head]
            on_head = [
                ci
                for ci in all_head_ci
                if pr_merged_dt is None or ci["_ts"] <= pr_merged_dt
            ]
            if not on_head:
                continue
            pending_on_head = list((pending_runs_by_head or {}).get(cand_head, ()))
            on_head.sort(
                key=lambda r: (
                    r["_ts"],
                    int(r.get("run_id") or r.get("check_run_id") or 0),
                    int(r.get("attempt") or 1),
                    str(r.get("fingerprint") or ""),
                )
            )
            slot_registered_at: dict[tuple[str, str, str], datetime] = dict(
                (slot_started_by_head or {}).get(cand_head, {})
            )
            for ci in all_head_ci:
                slot = _closure_slot(ci, run_events_by_id, run_workflow_ids_by_id)
                for ts_key in ("created_at", "run_started_at", "started_at"):
                    reg_dt = parse_iso_utc(ci.get(ts_key))
                    if reg_dt is not None:
                        if slot not in slot_registered_at or reg_dt < slot_registered_at[slot]:
                            slot_registered_at[slot] = reg_dt
            for p_run in pending_on_head:
                p_slot = p_run.get("slot")
                p_reg = p_run.get("registered_at") or p_run.get("started_at")
                if isinstance(p_slot, tuple) and isinstance(p_reg, datetime):
                    if p_slot not in slot_registered_at or p_reg < slot_registered_at[p_slot]:
                        slot_registered_at[p_slot] = p_reg

            def _supersedes(cand: Mapping[str, Any], prev: Mapping[str, Any]) -> bool:
                c_start = _ci_exec_start(cand)
                p_start = _ci_exec_start(prev)
                c_id = int(cand.get("run_id") or cand.get("check_run_id") or 0)
                p_id = int(prev.get("run_id") or prev.get("check_run_id") or 0)
                c_att = int(cand.get("attempt") or 1)
                p_att = int(prev.get("attempt") or 1)
                if c_start is not None and p_start is not None and c_start != p_start:
                    return c_start > p_start
                if c_id > 0 and p_id > 0 and (c_id, c_att) != (p_id, p_att):
                    return (c_id, c_att) > (p_id, p_att)
                return (cand["_ts"], c_id, c_att) >= (prev["_ts"], p_id, p_att)

            all_slots_on_head = {
                _closure_slot(ci, run_events_by_id, run_workflow_ids_by_id) for ci in all_head_ci
            }
            state_by_slot: dict[tuple[str, str, str], dict[str, Any]] = {}
            idx_ci = 0
            while idx_ci < len(on_head):
                step_ts = on_head[idx_ci]["_ts"]
                if _head_superseded_at(cand_head, step_ts):
                    break
                while idx_ci < len(on_head) and on_head[idx_ci]["_ts"] == step_ts:
                    ci = on_head[idx_ci]
                    slot = _closure_slot(ci, run_events_by_id, run_workflow_ids_by_id)
                    prev = state_by_slot.get(slot)
                    if prev is None or _supersedes(ci, prev):
                        state_by_slot[slot] = ci
                    idx_ci += 1

                relevant_slots = {
                    s
                    for s in all_slots_on_head
                    if (reg := slot_registered_at.get(s)) is None or reg <= step_ts
                }
                if not relevant_slots.issubset(state_by_slot):
                    continue
                blocked_by_pending = False
                for p_run in pending_on_head:
                    p_slot = p_run.get("slot")
                    p_attempt = int(p_run.get("attempt") or 1)
                    p_id = int(p_run.get("id") or 0)
                    p_obs_key = (
                        (cand_head, str(p_slot[0]), p_id, p_attempt)
                        if isinstance(p_slot, tuple) and p_slot and p_id > 0
                        else None
                    )
                    done = state_by_slot.get(p_slot) if isinstance(p_slot, tuple) else None
                    p_reg = (
                        slot_registered_at.get(p_slot)
                        if isinstance(p_slot, tuple)
                        else None
                    ) or p_run.get("registered_at") or p_run.get("started_at")
                    if p_obs_key in observed_pending_reg:
                        obs_dt = observed_pending_reg[p_obs_key]
                        if obs_dt is None:
                            p_reg = None
                        elif p_reg is None or obs_dt < p_reg:
                            p_reg = obs_dt
                    if done is None:
                        if isinstance(p_reg, datetime) and p_reg > step_ts:
                            continue
                        blocked_by_pending = True
                        break
                    if p_attempt == 1:
                        p_cands = [
                            t
                            for t in (p_run.get("registered_at"), p_run.get("started_at"))
                            if isinstance(t, datetime)
                        ]
                        p_eff_start = min(p_cands) if p_cands else None
                    else:
                        p_eff_start = (
                            p_run.get("started_at")
                            if isinstance(p_run.get("started_at"), datetime)
                            else None
                        )
                    if p_obs_key in observed_pending_reg:
                        obs_dt = observed_pending_reg[p_obs_key]
                        if obs_dt is None:
                            p_eff_start = None
                        elif p_eff_start is None or obs_dt < p_eff_start:
                            p_eff_start = obs_dt
                    if isinstance(p_eff_start, datetime) and p_eff_start > step_ts:
                        continue
                    done_attempt = int(done.get("attempt") or 1)
                    done_id = int(done.get("run_id") or done.get("check_run_id") or 0)
                    if (
                        p_eff_start is None
                        and done_id > 0
                        and p_id == done_id
                        and p_attempt > done_attempt
                        and done["_ts"] == step_ts
                    ):
                        continue
                    if (
                        done_id > 0
                        and p_id > done_id
                        and p_eff_start is None
                        and not (isinstance(p_slot, tuple) and p_slot and p_slot[0] == "check")
                    ):
                        continue
                    blocked_by_pending = True
                    break
                if blocked_by_pending:
                    continue
                blocked_by_in_flight = False
                for later_ci in all_head_ci:
                    if later_ci["_ts"] <= step_ts:
                        continue
                    later_src = str(later_ci.get("source") or "")
                    later_id = int(later_ci.get("run_id") or later_ci.get("check_run_id") or 0)
                    later_att = int(later_ci.get("attempt") or 1)
                    later_obs_key = (
                        (cand_head, later_src, later_id, later_att) if later_id > 0 else None
                    )
                    later_start = _ci_exec_start(later_ci)
                    if later_obs_key in observed_pending_reg:
                        obs_dt = observed_pending_reg[later_obs_key]
                        if obs_dt is None:
                            blocked_by_in_flight = True
                            break
                        if later_start is None or obs_dt < later_start:
                            later_start = obs_dt
                    if later_start is not None and later_start > step_ts:
                        continue
                    if later_start is None:
                        later_slot = _closure_slot(
                            later_ci, run_events_by_id, run_workflow_ids_by_id
                        )
                        done_same = state_by_slot.get(later_slot)
                        done_same_id = (
                            int(done_same.get("run_id") or done_same.get("check_run_id") or 0)
                            if done_same is not None
                            else 0
                        )
                        done_same_att = (
                            int(done_same.get("attempt") or 1) if done_same is not None else 0
                        )
                        if (
                            later_src == "actions"
                            and later_id > 0
                            and done_same is not None
                            and later_id == done_same_id
                            and later_att > done_same_att
                            and done_same["_ts"] == step_ts
                        ):
                            continue
                    blocked_by_in_flight = True
                    break
                if blocked_by_in_flight:
                    continue
                def _match_required_slot(req_slot: tuple[str, str, str]) -> dict[str, Any] | None:
                    found = state_by_slot.get(req_slot)
                    if (
                        found is None
                        and req_slot[0] == "actions"
                        and (req_slot[2] == "" or not req_slot[1].startswith("id:"))
                    ):
                        req_has_id = req_slot[1].startswith("id:")
                        fallback_matches = [
                            v
                            for (s_src, s_wf, s_ev), v in state_by_slot.items()
                            if s_src == "actions"
                            and (
                                s_wf == req_slot[1]
                                if req_has_id
                                else str(v.get("workflow") or "") == req_slot[1]
                            )
                            and (not req_slot[2] or s_ev == req_slot[2])
                        ]
                        if len(fallback_matches) == 1:
                            found = fallback_matches[0]
                    return found

                matched_open_ci: dict[str, Any] | None = None
                if required_open_slots:
                    all_required_passed = True
                    for req_slot in required_open_slots:
                        matched = _match_required_slot(req_slot)
                        if matched is None or matched.get("conclusion") not in CI_SUCCESS_CONCLUSIONS:
                            all_required_passed = False
                            break
                        if req_slot == open_slot:
                            matched_open_ci = matched
                    if not all_required_passed:
                        continue
                if not all(
                    r.get("conclusion") in _PASSING_OR_SKIPPED_CONCLUSIONS
                    for r in state_by_slot.values()
                ):
                    continue
                passing_slots = [
                    r
                    for r in state_by_slot.values()
                    if r.get("conclusion") in CI_SUCCESS_CONCLUSIONS
                ]
                if not passing_slots:
                    continue
                qualifying_ci = max(state_by_slot.values(), key=lambda r: r["_ts"])
                if cand_head == open_head:
                    open_id = int(claim.get("run_id") or claim.get("check_run_id") or 0)
                    open_attempt = int(claim.get("attempt") or 1)
                    re_ran_higher = matched_open_ci is not None and (
                        int(matched_open_ci.get("attempt") or 1) > open_attempt
                        or (
                            open_id > 0
                            and int(
                                matched_open_ci.get("run_id")
                                or matched_open_ci.get("check_run_id")
                                or 0
                            )
                            > open_id
                        )
                    )
                    ref_ts = (
                        matched_open_ci["_ts"]
                        if matched_open_ci is not None
                        else qualifying_ci["_ts"]
                    )
                    if not (ref_ts > open_ts or (ref_ts == open_ts and re_ran_higher)):
                        continue
                eff_dt = qualifying_ci["_ts"] if qualifying_ci["_ts"] >= open_ts else open_ts
                eff_iso = (
                    str(qualifying_ci["observed_at"])
                    if qualifying_ci["_ts"] >= open_ts
                    else str(claim["open_ci_ts"])
                )
                candidates.append(
                    (
                        eff_dt,
                        2,
                        "ci_passed",
                        eff_iso,
                        cand_head,
                        {},
                    )
                )
                break

        if not candidates:
            continue
        candidates.sort(key=lambda item: (item[0], item[1]))
        _close_dt, _tie, closed_by, close_iso, close_head, extra_fields = candidates[0]
        ci_meta = {k: claim[k] for k in _CLAIM_CI_FIELDS if claim.get(k) is not None}
        events.append(
            _base(
                "claim_checked",
                repo,
                pr,
                claim_subject,
                head_sha=close_head,
                checkin_state_id=state_id,
                excerpt=claim["excerpt"],
                ci_conclusion=claim["ci_conclusion"],
                **ci_meta,
                status="closed",
                closed_by=closed_by,
                **extra_fields,
                observed_at=close_iso,
                fingerprint=claim_fingerprint(pr, state_id, "closed"),
            )
        )

    return events, claim_records
