"""The GitHub outcome observer's reading half and dry run
(agents/github_observer; docs/proposals/active/github-outcome-observer-v0.md).

The JSON under tests/fixtures/github_observer was recorded from the GitHub
REST API on 2026-11-14 and trimmed to the fields the observer reads: an open
pull request with failed and passing CI on several heads and review records
from an owner and from a registered App, and a merged pull request's timeline.
Cases GitHub did not happen to produce that day (a reopen, a re-run, an
untrusted marker) are derived from those recordings in the test that needs
them, so every shape still starts from a real response.
"""

from __future__ import annotations

import copy
import http.client
import importlib.util
import io
import itertools
import json
import socket
import sys
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from agents.github_observer import events as ev
from agents.github_observer import observer as obs
from agents.github_observer.store import FingerprintStore, read_only_fingerprints, read_only_pending

REPO_ROOT = Path(__file__).resolve().parents[1]
FIXTURES = REPO_ROOT / "tests" / "fixtures" / "github_observer"
REPO = "example/repo"
RID = "1110227889"  # the recorded pull requests' base.repo.id
AGENT = "6bccb016-774c-44cf-90a0-612d2117f607"
APP_ID, APP_ACTOR_ID = 5306351, 342195540
HEAD = "7d51a443591c576096ca38b967d7461d07910d57"
SINCE = datetime(2026, 11, 1, tzinfo=timezone.utc)

# GitHub's own rendering (body_html) of every Markdown body the footer tests
# use, keyed by the body. See the fixture's ``_source`` for how it was made.
_RENDERED = {
    case["body"]: case
    for case in json.loads((FIXTURES / "rendered_bodies.json").read_text())["cases"]
}

_REAL_TIMELINE_READER = obs.UnitaresTimelineReader


class _EmptyTimelineReader:
    def __init__(self, *args, **kwargs):
        pass

    def checkins(self, agent_uuid: str, *, hours: int = 168) -> list[dict]:
        return []


@pytest.fixture(autouse=True)
def _hermetic_timeline_default(monkeypatch):
    """Keep Stage 1 CLI tests hermetic from any live server on 127.0.0.1:8767."""
    monkeypatch.setattr(obs, "UnitaresTimelineReader", _EmptyTimelineReader)


def footer_of(body: str | None) -> str | None:
    """The footer GitHub's rendering of a Markdown body names.

    The observer reads ``body_html``, which only GitHub produces, so a test
    body needs its recorded rendering in rendered_bodies.json.
    """
    if body is None:
        return ev.agent_uuid_from_body_html(None)
    case = _RENDERED.get(body)
    if case is None:
        raise AssertionError(
            f"no GitHub rendering recorded for {body!r}: render it with POST /markdown "
            "(mode=gfm) and add it to tests/fixtures/github_observer/rendered_bodies.json"
        )
    return ev.agent_uuid_from_body_html(case["github_html"])


def load(name: str):
    return json.loads((FIXTURES / name).read_text())


@pytest.fixture
def pr_open():
    return load("pr_open.json")


@pytest.fixture
def comments():
    return load("comments.json")


class FakeReader:
    """Serves the recordings through the observer's Reader interface."""

    def __init__(self, pulls=None):
        self._pulls = pulls if pulls is not None else [load("pr_open.json"), load("pr_merged.json")]
        self.failed_job_reads: list[tuple[int, int]] = []

    def pulls(self, repo, since):
        return copy.deepcopy(self._pulls)

    def timeline(self, repo, number):
        return load("timeline_open.json" if number == 3259 else "timeline_merged.json")

    def comments(self, repo, number):
        return load("comments.json") if number == 3259 else []

    def commit_shas(self, repo, number):
        return [c["sha"] for c in load("pr_commits.json")] if number == 3259 else []

    def workflow_runs(self, repo, branch):
        return load("workflow_runs.json")["workflow_runs"]

    def run_attempt(self, repo, run_id, attempt):
        raise AssertionError("no recorded run has an earlier attempt")

    def check_runs(self, repo, sha):
        return load("check_runs.json")["check_runs"]

    def failed_jobs(self, repo, run_id, attempt):
        self.failed_job_reads.append((run_id, attempt))
        path = FIXTURES / f"jobs_{run_id}_{attempt}.json"
        if not path.exists():
            return []
        return [j["name"] for j in json.loads(path.read_text())["jobs"] if j["conclusion"] == "failure"]


def cycle(reader, *, known=frozenset(), trusted_apps=None, writer=None, mark=None):
    out = io.StringIO()
    counts = obs.run_cycle(
        reader,
        [REPO],
        writer or obs.DryRunWriter(out),
        seen=known.__contains__,
        mark=mark or (lambda fingerprint, event_type: None),
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID} if trusted_apps is None else trusted_apps,
    )
    return counts, [json.loads(line) for line in out.getvalue().splitlines()]


# --- who a pull request is attributed to ---------------------------------


def test_the_footer_names_the_subject(pr_open):
    assert ev.agent_uuid_from_body_html(pr_open["body_html"]) == AGENT


def test_the_last_footer_wins_and_quoted_or_fenced_ones_do_not_count():
    other = "11111111-2222-3333-4444-555555555555"
    body = "\n".join(
        [
            f"UNITARES agent: {other}",
            "> UNITARES agent: aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
            "```",
            "UNITARES agent: bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
            "```",
            f"UNITARES agent: {AGENT}",
            "```text",
            "UNITARES agent: cccccccc-cccc-cccc-cccc-cccccccccccc",
            "```",
        ]
    )
    assert footer_of(body) == AGENT


@pytest.mark.parametrize(
    "body", [None, "", "no footer here", "UNITARES agent: not-a-uuid", "UNITARES agent: " + "z" * 36]
)
def test_a_body_without_a_valid_footer_names_nobody(body):
    assert footer_of(body) is None


def test_an_unsigned_pull_request_is_counted_and_skipped(pr_open):
    unsigned = dict(pr_open, body="Fixes a thing.", body_html="<p>Fixes a thing.</p>")
    counts, events = cycle(FakeReader(pulls=[unsigned]))
    assert events == []
    assert counts["prs_unsigned"] == 1 and counts["prs_read"] == 0


# --- pull request state ---------------------------------------------------


def test_an_open_pull_request_has_only_its_opening(pr_open):
    events = ev.pr_state_events(REPO, pr_open, load("timeline_open.json"), AGENT)
    assert [(e["type"], e["fingerprint"]) for e in events] == [
        ("github.pr_opened", f"{RID}#3259:opened")
    ]
    assert events[0]["agent_uuid"] == AGENT and events[0]["head_sha_at_observation"] == HEAD
    assert events[0]["pr_author"] == {"association": "CONTRIBUTOR", "id": APP_ACTOR_ID, "type": "Bot"}


def test_a_merge_folds_the_close_github_emits_with_it():
    timeline = load("timeline_merged.json")
    # The recording itself is the API fact this rests on.
    assert [e["event"] for e in timeline][-2:] == ["merged", "closed"]
    events = ev.pr_state_events(REPO, load("pr_merged.json"), timeline, AGENT)
    assert [e["type"] for e in events] == ["github.pr_opened", "github.pr_merged"]
    merged = events[1]
    assert merged["fingerprint"] == f"{RID}#3256:state:36009921873"
    assert merged["merge_commit_sha"].startswith("d95e7e95")


def test_a_close_a_reopen_and_a_second_close_are_three_facts(pr_open):
    timeline = [
        {"id": 1, "event": "closed", "created_at": "2026-11-10T00:00:00Z", "commit_id": None},
        {"id": 2, "event": "reopened", "created_at": "2026-11-11T00:00:00Z", "commit_id": None},
        {"id": 3, "event": "closed", "created_at": "2026-11-12T00:00:00Z", "commit_id": None},
    ]
    events = ev.pr_state_events(REPO, pr_open, timeline, AGENT)
    assert [e["type"] for e in events[1:]] == [
        "github.pr_closed",
        "github.pr_reopened",
        "github.pr_closed",
    ]
    assert len({e["fingerprint"] for e in events}) == 4


def test_a_close_before_a_later_merge_is_kept(pr_open):
    timeline = [
        {"id": 1, "event": "closed", "created_at": "2026-11-10T00:00:00Z", "commit_id": None},
        {"id": 2, "event": "reopened", "created_at": "2026-11-11T00:00:00Z", "commit_id": None},
        {"id": 3, "event": "merged", "created_at": "2026-11-12T00:00:00Z", "commit_id": "abc"},
        {"id": 4, "event": "closed", "created_at": "2026-11-12T00:00:00Z", "commit_id": None},
    ]
    events = ev.pr_state_events(REPO, pr_open, timeline, AGENT)
    assert [e["type"] for e in events[1:]] == [
        "github.pr_closed",
        "github.pr_reopened",
        "github.pr_merged",
    ]


# --- CI -------------------------------------------------------------------


def other_pr(run, number=1):
    """A run GitHub associates with another pull request on a reused branch."""
    return dict(run, pull_requests=[{"number": number, "base": {"repo": {"id": int(RID)}}}])


def ci(pr_open, runs=None, checks=None, **kwargs):
    return ev.ci_events(
        REPO,
        pr_open,
        load("workflow_runs.json")["workflow_runs"] if runs is None else runs,
        load("check_runs.json")["check_runs"] if checks is None else checks,
        AGENT,
        pr_commit_shas=[c["sha"] for c in load("pr_commits.json")],
        **kwargs,
    )


def test_each_completed_run_and_each_other_app_check_is_one_event(pr_open):
    events = ci(pr_open, failed_jobs={(43534989292, 1): ["smoke"]})
    by_fp = {e["fingerprint"]: e for e in events}
    assert len(by_fp) == len(events) == 6
    failed = by_fp[f"{RID}#3259:ci:43534989292:1"]
    assert failed["conclusion"] == "failure" and failed["failed_jobs"] == ["smoke"]
    assert failed["head_sha"].startswith("262a42ab")  # an earlier head of the same PR
    assert by_fp[f"{RID}#3259:ci:43539563127:1"]["conclusion"] == "success"
    codeql = by_fp[f"{RID}#3259:check:132276839439:success"]
    assert codeql["source"] == "check" and codeql["app"] == "github-advanced-security"


def test_the_review_check_and_actions_check_runs_are_not_repeated(pr_open):
    events = ci(pr_open)
    assert all(e["workflow"] != "review" for e in events)
    # Three of the four recorded check runs belong to the Actions app, whose
    # workflow runs already report them.
    assert [e["workflow"] for e in events if e["source"] == "check"] == ["CodeQL"]


def test_a_run_still_in_progress_is_not_reported(pr_open):
    runs = load("workflow_runs.json")["workflow_runs"]
    runs[0] = dict(runs[0], status="in_progress", conclusion=None)
    assert f"{RID}#3259:ci:{runs[0]['id']}:1" not in {e["fingerprint"] for e in ci(pr_open, runs)}


class RerunReader(FakeReader):
    """The API's real shape for a re-run: the run list carries ONE entry per
    run id, at its latest attempt; an earlier attempt is a separate read."""

    def __init__(self):
        super().__init__(pulls=[load("pr_open.json")])
        self.attempt_reads: list[tuple[int, int]] = []

    def workflow_runs(self, repo, branch):
        runs = super().workflow_runs(repo, branch)
        runs[2] = dict(runs[2], run_attempt=2, conclusion="success")
        return runs

    def run_attempt(self, repo, run_id, attempt):
        self.attempt_reads.append((run_id, attempt))
        first = load("workflow_runs.json")["workflow_runs"][2]
        assert (first["id"], first["conclusion"]) == (run_id, "failure")
        return dict(first, run_attempt=attempt)


def test_the_failed_first_attempt_of_a_rerun_is_reported_with_the_passing_one():
    reader = RerunReader()
    _, events = cycle(reader)
    by_fp = {e["fingerprint"]: e for e in events}
    assert by_fp[f"{RID}#3259:ci:43534989292:1"]["conclusion"] == "failure"
    assert by_fp[f"{RID}#3259:ci:43534989292:1"]["failed_jobs"] == ["smoke"]
    assert by_fp[f"{RID}#3259:ci:43534989292:2"]["conclusion"] == "success"
    assert reader.attempt_reads == [(43534989292, 1)]


def test_an_attempt_already_written_is_not_read_again():
    reader = RerunReader()
    cycle(reader, known=frozenset({f"{RID}#3259:ci:43534989292:1"}))
    assert reader.attempt_reads == []
    assert (43534989292, 1) not in reader.failed_job_reads


def test_a_run_waiting_for_approval_is_not_a_result(pr_open):
    runs = load("workflow_runs.json")["workflow_runs"]
    runs[0] = dict(runs[0], conclusion="action_required")
    assert f"{RID}#3259:ci:{runs[0]['id']}:1" not in {e["fingerprint"] for e in ci(pr_open, runs)}


def test_the_current_head_counts_even_when_the_commit_list_is_cut_short(pr_open):
    events = ev.ci_events(
        REPO,
        pr_open,
        [other_pr(run) for run in load("workflow_runs.json")["workflow_runs"]],
        [],
        AGENT,
        pr_commit_shas=[],
    )
    assert {e["head_sha"] for e in events} == {HEAD}


def test_a_run_on_a_commit_outside_the_pull_request_is_left_out(pr_open):
    runs = load("workflow_runs.json")["workflow_runs"]
    stray = other_pr(dict(runs[0], id=1, head_sha="0" * 40))
    assert f"{RID}#3259:ci:1:1" not in {e["fingerprint"] for e in ci(pr_open, [*runs, stray])}


def test_a_rewritten_check_run_is_keyed_by_its_conclusion(pr_open):
    checks = load("check_runs.json")["check_runs"]
    codeql = next(c for c in checks if c["name"] == "CodeQL")
    rewritten = dict(codeql, conclusion="failure")
    fingerprints = {e["fingerprint"] for e in ci(pr_open, checks=[codeql, rewritten])}
    assert fingerprints >= {
        f"{RID}#3259:check:{codeql['id']}:success",
        f"{RID}#3259:check:{codeql['id']}:failure",
    }


def test_failed_jobs_are_read_only_for_failed_runs_of_this_pull_request(pr_open):
    class WithStray(FakeReader):
        def workflow_runs(self, repo, branch):
            runs = super().workflow_runs(repo, branch)
            # A failed run on the same branch name but a commit of another PR.
            return [*runs, other_pr(dict(runs[2], id=7, head_sha="0" * 40))]

    reader = WithStray(pulls=[pr_open])
    cycle(reader)
    assert sorted(reader.failed_job_reads) == [(43528403669, 1), (43534989292, 1)]


# --- review records -------------------------------------------------------


def test_records_from_an_owner_and_a_registered_app_are_admitted(pr_open, comments):
    events, untrusted = ev.review_events(
        REPO, pr_open, comments, AGENT, trusted_apps={APP_ID: APP_ACTOR_ID}
    )
    assert untrusted == 0
    assert [(e["comment_id"], e["verdict"], e["findings"]) for e in events] == [
        (6854328344, "FINDINGS", 4),
        (6866483548, "FAILED", 0),
        (6876306245, "FINDINGS", 1),
    ]
    last = events[-1]
    assert last["fingerprint"] == f"{RID}#3259:review:6876306245"
    assert last["head_sha"] == HEAD and last["raw"] is True and last["disposed"] is False
    assert last["reviewer"] == "codex:gpt-6.1-sol-independent"


def test_an_app_the_deployment_did_not_register_is_not_admitted(pr_open, comments):
    events, untrusted = ev.review_events(REPO, pr_open, comments, AGENT, trusted_apps={})
    assert [e["comment_id"] for e in events] == [6854328344]
    assert untrusted == 2


def test_a_pasted_marker_from_an_outsider_is_ignored(pr_open, comments):
    owner = next(c for c in comments if c["author_association"] == "OWNER")
    pasted = dict(owner, id=99, author_association="NONE", performed_via_github_app=None)
    # A body or login claiming an App changes nothing: only GitHub's own
    # provenance fields are read.
    claiming = dict(pasted, id=100, user={"id": APP_ACTOR_ID, "type": "User", "login": "x[bot]"})
    events, untrusted = ev.review_events(
        REPO, pr_open, [pasted, claiming], AGENT, trusted_apps={APP_ID: APP_ACTOR_ID}
    )
    assert events == [] and untrusted == 2


def test_a_comment_without_a_marker_is_not_a_record(pr_open, comments):
    plain = next(c for c in comments if "unitares-review v1" not in c["body"])
    assert ev.review_events(REPO, pr_open, [plain], AGENT, trusted_apps={}) == ([], 0)


def test_a_legacy_record_has_no_head_and_a_disposition_is_flagged():
    legacy = "<!-- unitares-review v1 key=abc verdict=CLEAN findings=0 disposed=1 reviewer=codex -->"
    assert ev.parse_review_marker(legacy) == {
        "key": "abc",
        "verdict": "CLEAN",
        "findings": 0,
        "disposed": True,
        "reviewer": "codex",
        "head_sha": None,
    }


@pytest.mark.parametrize(
    "body",
    [
        "<!-- unitares-review v1 key=abc verdict=MAYBE findings=0 -->",
        "<!-- unitares-review v1 verdict=CLEAN findings=0 -->",
        "<!-- unitares-review v1 key=abc verdict=CLEAN findings=many -->",
        "<!-- unitares-review-waiver v1 key=abc -->",
    ],
)
def test_a_marker_the_gate_does_not_write_is_not_a_record(body):
    assert ev.parse_review_marker(body) is None


def test_the_trusted_associations_match_the_review_gate():
    script = REPO_ROOT / "scripts" / "dev" / "review_gate.py"
    spec = importlib.util.spec_from_file_location("review_gate_for_observer_parity", script)
    gate = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = gate
    try:
        spec.loader.exec_module(gate)
        assert ev.TRUSTED_ASSOCIATIONS == gate.TRUSTED_ASSOCIATIONS
        assert ev.REVIEW_MARKER == gate.MARKER
        for comment in load("comments.json"):
            assert ev.trusted_review_comment(
                comment, gate.TRUSTED_REVIEW_APPS
            ) == gate.trusted_review_comment(comment)
    finally:
        sys.modules.pop(spec.name, None)


# --- a whole poll ---------------------------------------------------------


def test_a_poll_reports_every_fact_once_and_only_github_types():
    counts, events = cycle(FakeReader())
    assert counts["prs_read"] == 2 and counts["prs_failed"] == 0
    assert counts["events_new"] == len(events) == 12
    assert {e["type"] for e in events} <= ev.EVENT_TYPES
    assert len({e["fingerprint"] for e in events}) == len(events)
    assert all(e["agent_uuid"] == AGENT and e["repo"] == REPO for e in events)
    assert all(e["fingerprint"].startswith(RID + "#") for e in events)
    # Nothing an event carries is a judgement about the agent.
    forbidden = {"severity", "risk", "verdict_for_agent", "score", "penalty"}
    assert not any(forbidden & set(e) for e in events)


def test_a_second_poll_with_a_durable_store_reports_nothing(tmp_path):
    path = tmp_path / "state" / "emitted.sqlite3"
    store = FingerprintStore(path)
    first, _ = cycle(FakeReader(), known=frozenset(), mark=store.add)
    store.close()

    reopened = FingerprintStore(path)  # an observer restart
    assert reopened.count() == first["events_new"] == 12
    second, events = cycle(FakeReader(), known=read_only_fingerprints(path), mark=reopened.add)
    assert events == [] and second["events_new"] == 0 and second["events_known"] == 12
    assert reopened.add("x", "github.pr_opened") is True
    assert reopened.add("x", "github.pr_opened") is False


def test_a_write_that_fails_is_not_marked_and_is_tried_again():
    class Refusing:
        def write(self, event):
            return False

    marked: list[str] = []
    counts, _ = cycle(FakeReader(), writer=Refusing(), mark=lambda fp, t: marked.append(fp))
    assert marked == [] and counts["writes_failed"] == 12 and counts["events_new"] == 0


def test_a_pull_request_that_cannot_be_read_does_not_stop_the_others(pr_open):
    class Flaky(FakeReader):
        def comments(self, repo, number):
            if number == 3259:
                raise obs.GitHubError("GitHub returned HTTP 502 for a read")
            return super().comments(repo, number)

    counts, events = cycle(Flaky())
    assert counts["prs_failed"] == 1 and counts["prs_read"] == 1
    assert {e["pr"] for e in events} == {3256}


# --- the dry run and the client ------------------------------------------


def test_the_dry_run_writes_nothing_and_live_mode_requires_operator_token(tmp_path, monkeypatch, capsys):
    state = tmp_path / "emitted.sqlite3"
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.delenv("GITHUB_OBSERVER_TRUSTED_APPS", raising=False)
    monkeypatch.delenv("UNITARES_OPERATOR_TOKEN", raising=False)
    monkeypatch.setattr(obs, "GitHubReader", lambda client: FakeReader())

    args = ["--repo", REPO, "--state-path", str(state), "--trusted-app", f"{APP_ID}:{APP_ACTOR_ID}"]
    assert obs.main([*args, "--dry-run"]) == 0
    captured = capsys.readouterr()
    events = [json.loads(line) for line in captured.out.splitlines()]
    assert len(events) == 12
    assert json.loads(captured.err)["events_new"] == 12
    assert not state.exists()  # a dry run does not create the store

    assert obs.main(args) == 2
    assert "UNITARES_OPERATOR_TOKEN" in capsys.readouterr().err


def test_the_dry_run_leaves_out_what_the_store_already_holds(tmp_path, monkeypatch, capsys):
    state = tmp_path / "emitted.sqlite3"
    store = FingerprintStore(state)
    store.add(f"{RID}#3259:opened", "github.pr_opened")
    store.close()
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setattr(obs, "GitHubReader", lambda client: FakeReader())
    args = ["--repo", REPO, "--state-path", str(state), "--trusted-app", f"{APP_ID}:{APP_ACTOR_ID}"]
    assert obs.main([*args, "--dry-run"]) == 0
    captured = capsys.readouterr()
    assert f"{RID}#3259:opened" not in captured.out
    assert json.loads(captured.err)["events_known"] == 1
    assert read_only_fingerprints(state) == {f"{RID}#3259:opened"}


def test_main_needs_a_token_and_a_well_formed_repo(monkeypatch, capsys):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    assert obs.main(["--repo", REPO, "--dry-run"]) == 2
    assert "GITHUB_TOKEN" in capsys.readouterr().err
    with pytest.raises(SystemExit):
        obs.main(["--repo", "not a repo", "--dry-run"])


def test_trusted_apps_are_pairs_of_integers():
    assert obs.parse_trusted_apps(["1:2", "3:4, 5:6", ""]) == {1: 2, 3: 4, 5: 6}
    with pytest.raises(ValueError):
        obs.parse_trusted_apps(["1"])


class _Response:
    def __init__(self, body, link=None):
        self._body, self.headers = json.dumps(body).encode(), {"Link": link} if link else {}

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def test_the_client_only_sends_gets_follows_pages_and_stays_on_its_host():
    seen: list[tuple[str, str]] = []
    pages = {
        "https://api.example/repos/o/r/pulls?per_page=100&state=open": _Response(
            [{"number": 1}], '<https://api.example/repos/o/r/pulls?page=2>; rel="next"'
        ),
        "https://api.example/repos/o/r/pulls?page=2": _Response(
            [{"number": 2}], '<https://elsewhere.example/steal>; rel="next"'
        ),
    }

    def opener(request, timeout):
        seen.append((request.get_method(), request.full_url))
        assert request.get_header("Authorization") == "Bearer secret"
        # ``full`` is what serves body_html, which the footer is read from.
        assert request.get_header("Accept") == "application/vnd.github.full+json"
        return pages[request.full_url]

    client = obs.GitHubClient("secret", "https://api.example", opener=opener)
    with pytest.raises(obs.GitHubError) as refused:
        client.get_all("/repos/o/r/pulls", {"state": "open"})
    assert "secret" not in str(refused.value)
    assert [method for method, _ in seen] == ["GET", "GET"]
    assert not [name for name in dir(client) if name.startswith(("post", "put", "patch", "delete"))]


def test_paging_stops_once_a_sorted_page_is_out_of_range():
    calls: list[str] = []

    def opener(request, timeout):
        calls.append(request.full_url)
        if "state=open" in request.full_url:
            return _Response([])
        return _Response(
            [{"updated_at": "2026-10-01T00:00:00Z"}],
            '<https://api.example/repos/o/r/pulls?page=2>; rel="next"',
        )

    reader = obs.GitHubReader(obs.GitHubClient("t", "https://api.example", opener=opener))
    # The closed list is sorted newest first, so a page that ends before the
    # window means every later page is older still.
    assert reader.pulls("o/r", SINCE) == []
    assert len([url for url in calls if "state=closed" in url]) == 1


# --- findings of the 2026-11-14 independent review -------------------------


@pytest.mark.parametrize(
    "hidden",
    [
        "<!--\nUNITARES agent: {other}\n-->",
        "<!-- UNITARES agent: {other} -->",
        "<!--\nUNITARES agent: {other}",  # never closed: hidden to the end
        "> quoted paragraph\nUNITARES agent: {other}",  # lazy continuation
        "    UNITARES agent: {other}",  # indented code
        "text\u2028UNITARES agent: {other}",  # not a line break on GitHub
        "UNITARES agent: ----{compact}",  # not the 8-4-4-4-12 form
    ],
)
def test_a_footer_the_rendered_body_does_not_show_names_nobody(hidden):
    other = "11111111-2222-3333-4444-555555555555"
    body = f"UNITARES agent: {AGENT}\n\n" + hidden.format(other=other, compact=other.replace("-", ""))
    assert footer_of(body) == AGENT


def test_a_footer_after_a_closed_comment_or_quote_counts_again():
    body = f"<!-- note -->\n> quote\n\nUNITARES agent: {AGENT.upper()}\n"
    assert footer_of(body) == AGENT


def test_a_footer_typed_by_someone_the_deployment_does_not_trust_is_skipped(pr_open):
    # The recorded pull requests were opened by a registered App's bot. With no
    # App registered they are a stranger's, whatever the footer says.
    counts, events = cycle(FakeReader(), trusted_apps={})
    assert events == [] and counts["prs_untrusted_author"] == 2 and counts["prs_read"] == 0
    # An owner's pull request needs no registration.
    owner = dict(pr_open, author_association="OWNER", user={"id": 1, "type": "User", "login": "o"})
    counts, events = cycle(FakeReader(pulls=[owner]), trusted_apps={})
    assert counts["prs_read"] == 1 and events
    # A stranger's bot, or a user whose id equals a registered bot's, is not.
    for user in ({"id": 9, "type": "Bot"}, {"id": APP_ACTOR_ID, "type": "User"}, None):
        stranger = dict(pr_open, author_association="NONE", user=user)
        assert not ev.trusted_pr_author(stranger, {APP_ID: APP_ACTOR_ID})


def test_the_merge_close_is_folded_whatever_its_timestamp(pr_open):
    merged_pr = dict(pr_open, merged_at="2026-11-12T00:00:01Z")
    early_close = [
        {"id": 3, "event": "closed", "created_at": "2026-11-12T00:00:00Z", "commit_id": None},
        {"id": 4, "event": "merged", "created_at": "2026-11-12T00:00:01Z", "commit_id": "abc"},
    ]
    events = ev.pr_state_events(REPO, merged_pr, early_close, AGENT)
    assert [e["type"] for e in events] == ["github.pr_opened", "github.pr_merged"]
    # The merge is known from the pull request before its timeline event shows.
    events = ev.pr_state_events(REPO, merged_pr, early_close[:1], AGENT)
    assert [e["type"] for e in events] == ["github.pr_opened"]


def test_marker_attributes_are_tokenised_as_the_gate_does():
    script = REPO_ROOT / "scripts" / "dev" / "review_gate.py"
    spec = importlib.util.spec_from_file_location("review_gate_for_observer_tokens", script)
    gate = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = gate
    try:
        spec.loader.exec_module(gate)
        assert ev._RECORD_RE.pattern == gate.RECORD_RE.pattern
        for attrs in (
            "key=abc 9verdict=CLEAN findings=0",
            "key=abc verdict=CLEAN findings=0",
            "xkey=abc verdict=CLEAN",
            "key=abc verdict=FINDINGS findings=2 disposed=1 reviewer=a:b head=deadbeef",
            "key=abc verdict=CLEAN findings=x",
        ):
            body = f"<!-- unitares-review v1 {attrs} -->"
            ours, theirs = ev.parse_review_marker(body), gate.parse_record(body)
            assert (ours is None) == (theirs is None), attrs
            if ours is not None:
                assert (ours["key"], ours["verdict"], ours["findings"], ours["disposed"]) == (
                    theirs.key,
                    theirs.verdict,
                    theirs.findings,
                    theirs.disposed,
                )
    finally:
        sys.modules.pop(spec.name, None)


def test_the_admission_rule_matches_the_gate_over_every_shape():
    script = REPO_ROOT / "scripts" / "dev" / "review_gate.py"
    spec = importlib.util.spec_from_file_location("review_gate_for_observer_matrix", script)
    gate = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = gate
    try:
        spec.loader.exec_module(gate)
        (app_id, actor_id), = gate.TRUSTED_REVIEW_APPS.items()
        associations = ["OWNER", "MEMBER", "COLLABORATOR", "CONTRIBUTOR", "NONE", None]
        apps = [None, "app", {}, {"id": app_id}, {"id": str(app_id)}, {"id": True}, {"id": app_id + 1}]
        users = [
            None,
            "user",
            {},
            {"id": actor_id, "type": "Bot"},
            {"id": actor_id, "type": "User"},
            {"id": str(actor_id), "type": "Bot"},
            {"id": actor_id + 1, "type": "Bot"},
            {"id": True, "type": "Bot"},
        ]
        admitted = 0
        for association, app, user in itertools.product(associations, apps, users):
            comment = {
                "author_association": association,
                "performed_via_github_app": app,
                "user": user,
            }
            ours = ev.trusted_review_comment(comment, gate.TRUSTED_REVIEW_APPS)
            assert ours == gate.trusted_review_comment(comment), comment
            admitted += ours
        # Three associations times every app and user shape, plus the one
        # registered pair under each of the other three associations.
        assert admitted == 3 * len(apps) * len(users) + 3
    finally:
        sys.modules.pop(spec.name, None)


def test_the_configured_spelling_of_a_repository_does_not_change_a_fingerprint():
    def fingerprints(name):
        out = io.StringIO()
        obs.run_cycle(
            FakeReader(),
            [name],
            obs.DryRunWriter(out),
            seen=lambda fingerprint: False,
            mark=lambda fingerprint, event_type: None,
            since=SINCE,
            trusted_apps={APP_ID: APP_ACTOR_ID},
        )
        return {json.loads(line)["fingerprint"] for line in out.getvalue().splitlines()}

    assert fingerprints("example/repo") == fingerprints("EXAMPLE/Repo")


def test_a_malformed_pull_request_and_a_failing_repository_are_counted(pr_open):
    no_number = {k: v for k, v in pr_open.items() if k != "number"}
    no_repo_id = dict(pr_open, base={"ref": "master"})
    counts, events = cycle(FakeReader(pulls=[no_number, no_repo_id, pr_open]))
    assert counts["prs_failed"] == 2 and counts["prs_read"] == 1 and len(events) == 10

    class OneRepoDown(FakeReader):
        def pulls(self, repo, since):
            if repo == "down/repo":
                raise obs.GitHubError("GitHub returned HTTP 503 for a read")
            return super().pulls(repo, since)

    out = io.StringIO()
    counts = obs.run_cycle(
        OneRepoDown(),
        ["down/repo", REPO],
        obs.DryRunWriter(out),
        seen=lambda fingerprint: False,
        mark=lambda fingerprint, event_type: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
    )
    assert counts["repos_failed"] == 1 and counts["prs_read"] == 2


def test_a_pull_request_listed_twice_is_reported_once(pr_open):
    counts, events = cycle(FakeReader(pulls=[pr_open, pr_open]))
    assert len(events) == 10 == counts["events_new"] and counts["events_known"] == 10


def test_a_poll_that_could_not_read_something_exits_nonzero(tmp_path, monkeypatch, capsys):
    class Down(FakeReader):
        def comments(self, repo, number):
            raise obs.GitHubError("GitHub returned HTTP 502 for a read")

    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setattr(obs, "GitHubReader", lambda client: Down())
    args = ["--repo", REPO, "--state-path", str(tmp_path / "s"), "--trusted-app", f"{APP_ID}:{APP_ACTOR_ID}"]
    assert obs.main([*args, "--dry-run"]) == 1
    assert json.loads(capsys.readouterr().err)["prs_failed"] == 2


def test_skip_check_adds_to_the_review_check(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setattr(obs, "GitHubReader", lambda client: FakeReader())
    args = ["--repo", REPO, "--state-path", str(tmp_path / "s"), "--trusted-app", f"{APP_ID}:{APP_ACTOR_ID}"]
    assert obs.main([*args, "--dry-run", "--skip-check", "Review Gate"]) == 0
    workflows = {json.loads(line).get("workflow") for line in capsys.readouterr().out.splitlines()}
    assert "Review Gate" not in workflows and "review" not in workflows and "Tests" in workflows


def test_a_file_that_is_not_a_store_is_refused_and_an_odd_path_is_read(tmp_path, monkeypatch, capsys):
    not_a_store = tmp_path / "plain.sqlite3"
    not_a_store.write_text("not a database")
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    assert obs.main(["--repo", REPO, "--state-path", str(not_a_store), "--dry-run"]) == 2
    assert "could not be read" in capsys.readouterr().err

    odd = tmp_path / "a?b#c%20d" / "emitted.sqlite3"
    store = FingerprintStore(odd)
    store.add("x", "github.pr_opened")
    store.close()
    assert read_only_fingerprints(odd) == {"x"}


def _serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_a_redirect_is_refused_so_the_token_never_reaches_another_host():
    received: list[str | None] = []

    class Elsewhere(BaseHTTPRequestHandler):
        def do_GET(self):
            received.append(self.headers.get("Authorization"))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"[]")

        def log_message(self, *args):
            pass

    elsewhere = _serve(Elsewhere)

    class Api(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(302)
            self.send_header("Location", f"http://127.0.0.1:{elsewhere.server_port}/steal")
            self.end_headers()

        def log_message(self, *args):
            pass

    api = _serve(Api)
    try:
        client = obs.GitHubClient("secret", f"http://127.0.0.1:{api.server_port}")
        with pytest.raises(obs.GitHubError) as refused:
            client.get_all("/repos/o/r/pulls")
        assert received == [] and "secret" not in str(refused.value)
    finally:
        api.shutdown()
        elsewhere.shutdown()
        api.server_close()
        elsewhere.server_close()


def test_a_list_longer_than_the_page_cap_is_an_error_not_a_short_answer():
    def opener(request, timeout):
        return _Response([{"n": 1}], '<https://api.example/repos/o/r/issues/1/comments?page=2>; rel="next"')

    client = obs.GitHubClient("t", "https://api.example", opener=opener)
    with pytest.raises(obs.GitHubError, match="partial read"):
        client.get_all("/repos/o/r/issues/1/comments")


def test_a_body_cut_off_mid_read_is_a_github_error():
    class CutOff(_Response):
        def read(self):
            raise http.client.IncompleteRead(b"[")

    client = obs.GitHubClient("t", "https://api.example", opener=lambda request, timeout: CutOff([]))
    with pytest.raises(obs.GitHubError):
        client.get_all("/repos/o/r/pulls")

    def reset(request, timeout):
        raise ConnectionResetError

    with pytest.raises(obs.GitHubError):
        obs.GitHubClient("t", "https://api.example", opener=reset).get_all("/repos/o/r/pulls")


# --- findings of the 2026-11-16 review of #3263 ---------------------------


class ForcePushedReader(FakeReader):
    """The recordings after the agent force-pushed: the PR lists only its
    current head, but GitHub still associates the earlier runs with it."""

    def __init__(self):
        super().__init__(pulls=[load("pr_open.json")])

    def commit_shas(self, repo, number):
        return [HEAD]


def test_ci_results_from_a_head_that_was_force_pushed_away_are_kept():
    reader = ForcePushedReader()
    _, events = cycle(reader)
    by_fp = {e["fingerprint"]: e for e in events}
    replaced = by_fp[f"{RID}#3259:ci:43534989292:1"]
    assert replaced["conclusion"] == "failure" and replaced["failed_jobs"] == ["smoke"]
    assert replaced["head_sha"].startswith("262a42ab")
    assert by_fp[f"{RID}#3259:ci:43528403669:1"]["head_sha"].startswith("fe9a299e")
    assert sorted(reader.failed_job_reads) == [(43528403669, 1), (43534989292, 1)]


def test_an_association_with_the_same_number_in_another_repository_does_not_count(pr_open):
    runs = load("workflow_runs.json")["workflow_runs"]
    elsewhere = dict(
        runs[2], pull_requests=[{"number": 3259, "base": {"repo": {"id": int(RID) + 1}}}]
    )
    bare = dict(runs[2], id=8, pull_requests=[{"number": 3259}])
    events = ev.ci_events(REPO, pr_open, [elsewhere, bare], [], AGENT, pr_commit_shas=[HEAD])
    assert events == []


def test_an_earlier_attempt_on_a_replaced_head_is_still_read():
    class ForcePushedRerun(ForcePushedReader, RerunReader):
        def __init__(self):
            RerunReader.__init__(self)

    reader = ForcePushedRerun()
    _, events = cycle(reader)
    fingerprints = {e["fingerprint"] for e in events}
    assert {f"{RID}#3259:ci:43534989292:1", f"{RID}#3259:ci:43534989292:2"} <= fingerprints
    assert reader.attempt_reads == [(43534989292, 1)]


@pytest.mark.parametrize(
    "hidden",
    [
        # A second comment opened after the first one closes, never closed.
        "<!-- note --> <!-- unclosed\nUNITARES agent: {other}",
        # A comment that closes and reopens on its own closing line.
        "<!--\nnote\n--> <!--\nUNITARES agent: {other}\n-->",
        # Collapsed or preformatted HTML.
        "<details>\n<summary>more</summary>\n\nUNITARES agent: {other}\n\n</details>",
        "<details><summary>x</summary>\n<details>\n</details>\nUNITARES agent: {other}\n</details>",
        "<pre>\nUNITARES agent: {other}\n</pre>",
        "<PRE class=x>\n```\nUNITARES agent: {other}\n</pre>",
        # A comment opened on the line that opens a hiding block.
        "<details><!-- x -->\nUNITARES agent: {other}\n</details>",
        # A quote whose line also holds a comment; the next line continues it.
        "> quoted <!-- x -->\nUNITARES agent: {other}",
        "> quoted `code`\nUNITARES agent: {other}",
    ],
)
def test_a_footer_inside_a_later_comment_or_hiding_block_names_nobody(hidden):
    other = "11111111-2222-3333-4444-555555555555"
    body = f"UNITARES agent: {AGENT}\n\n" + hidden.format(other=other)
    assert footer_of(body) == AGENT


@pytest.mark.parametrize(
    "before",
    [
        "Write `<!--` to open a comment.\n\n",  # inline code opens nothing
        "Use ``a ` <!-- b`` here.\n\n",
        "<details><summary>log</summary>\n\nlong\n\n</details>\n\n",
        "<pre>\nout\n</pre>\n\n",
        "<!-- a --> text <!-- b -->\n\n",
        "A stray backtick ` and <!-- x --> on one line.\n\n",
    ],
)
def test_a_footer_after_inline_code_or_a_closed_block_counts(before):
    assert footer_of(before + f"UNITARES agent: {AGENT}") == AGENT


@pytest.mark.parametrize("indent", [" ", "  ", "   "])
def test_a_footer_indented_less_than_a_code_block_counts(indent):
    assert footer_of(f"Body.\n\n{indent}UNITARES agent: {AGENT}") == AGENT


def test_check_runs_are_read_with_every_run_of_each_name():
    urls: list[str] = []

    def opener(request, timeout):
        urls.append(request.full_url)
        return _Response({"check_runs": []})

    obs.GitHubReader(obs.GitHubClient("t", "https://api.example", opener=opener)).check_runs(
        "o/r", HEAD
    )
    # The default, filter=latest, would hide an earlier failed run of a check
    # that a re-run of the same name passed.
    assert urls == [f"https://api.example/repos/o/r/commits/{HEAD}/check-runs?per_page=100&filter=all"]


# Codex review of #3263 at 0ffb7ed4: literal HTML examples and multi-line code spans.
_UUID_A = "11111111-1111-4111-8111-111111111111"
_UUID_B = "22222222-2222-4222-8222-222222222222"


def test_indented_code_details_example_does_not_hide_the_footer():
    body = f"Example:\n\n    <details>\n\n---\nUNITARES agent: {_UUID_A}\n"
    assert footer_of(body) == _UUID_A


def test_quoted_pre_example_does_not_hide_the_footer():
    body = f"> <pre>\n\n---\nUNITARES agent: {_UUID_A}\n"
    assert footer_of(body) == _UUID_A


def test_multiline_code_span_footer_does_not_override_the_author():
    body = (
        f"---\nUNITARES agent: {_UUID_A}\n\n"
        f"Example: `text\nUNITARES agent: {_UUID_B}\nmore`\n"
    )
    assert footer_of(body) == _UUID_A


def test_unclosed_backtick_still_reads_a_later_paragraph_footer():
    body = f"A stray ` here\n\n---\nUNITARES agent: {_UUID_A}\n"
    assert footer_of(body) == _UUID_A


def test_code_span_closed_before_footer_line_keeps_footer_visible():
    body = f"See `a\nb` above\n\n---\nUNITARES agent: {_UUID_A}\n"
    assert footer_of(body) == _UUID_A


def test_indented_closing_tag_inside_pre_closes_the_block():
    body = f"<pre>\nlog\n    </pre>\n\n---\nUNITARES agent: {_UUID_A}\n"
    assert footer_of(body) == _UUID_A


def test_escaped_backtick_opens_no_code_span():
    body = f"---\nUNITARES agent: {_UUID_A}\n\nan escaped \\` and <!--\nUNITARES agent: {_UUID_B}\n-->\n"
    assert footer_of(body) == _UUID_A


# Issue #3277: the footer is read from GitHub's own rendering of the body
# (body_html) instead of with a hand-written Markdown line scanner.


def test_an_inline_comment_opener_never_closed_in_its_paragraph_is_text():
    # The 2026-11-14 scanner held this hid the next paragraph. Under CommonMark
    # an inline ``<!--`` must close inside its paragraph; this one does not, so
    # it is literal text, and GitHub shows the later footer (see the
    # rendered_bodies.json fixture).
    body = f"UNITARES agent: {_UUID_A}\n\ntext <!-- a --> b <!-- c\n\nUNITARES agent: {_UUID_B}\n"
    assert footer_of(body) == _UUID_B


@pytest.mark.parametrize(
    "body",
    [
        # Backticks are literal inside an HTML <pre> block, so `</pre>` closes it.
        f"<pre>\nlog `</pre>` tail\n\n---\nUNITARES agent: {_UUID_A}\n",
        f"---\nUNITARES agent: {_UUID_A}\n\n<pre>\nx ` y\nUNITARES agent: {_UUID_B}\n</pre>\n",
        # Backslash escapes count by parity: \\ is a literal backslash, and the
        # backtick after it opens a real code span.
        f"Write \\\\`<!--` literally.\n\n---\nUNITARES agent: {_UUID_A}\n",
        f"---\nUNITARES agent: {_UUID_A}\n\nWrite \\\\`x\nUNITARES agent: {_UUID_B}\nx` here\n",
        f"---\nUNITARES agent: {_UUID_A}\n\nan escaped \\\\\\` and <!--\nUNITARES agent: {_UUID_B}\n-->\n",
    ],
)
def test_pre_backticks_and_backslash_parity_follow_commonmark(body):
    assert footer_of(body) == _UUID_A


@pytest.mark.parametrize(
    "hidden",
    [
        "~~UNITARES agent: {b}~~",  # struck through
        "[link\nUNITARES agent: {b}\n](https://example.com)",  # link text
        "<details/>\n\nUNITARES agent: {b}",  # the slash does not close it
        "<details open>\n<summary>s</summary>\n\nUNITARES agent: {b}\n\n</details>",
        "<textarea>\n\nUNITARES agent: {b}",  # tagfilter: literal text, not a paragraph
    ],
)
def test_a_footer_that_is_not_a_plain_paragraph_line_names_nobody(hidden):
    body = f"---\nUNITARES agent: {_UUID_A}\n\n" + hidden.format(b=_UUID_B)
    assert footer_of(body) == _UUID_A


def test_the_end_of_a_quote_closes_a_details_opened_in_it():
    body = f"UNITARES agent: {_UUID_A}\n\n> <details>\n\nUNITARES agent: {_UUID_B}\n"
    assert footer_of(body) == _UUID_B


def test_a_line_break_ends_a_footer_line():
    body = f"UNITARES agent: {_UUID_A}  \nUNITARES agent: {_UUID_B}<br>more\n"
    assert footer_of(body) == _UUID_B


@pytest.mark.parametrize("case", list(_RENDERED.values()), ids=[str(i) for i in range(len(_RENDERED))])
def test_each_recorded_rendering_names_its_checked_footer(case):
    # ``expected`` was read by hand from GitHub's HTML when it was recorded.
    assert ev.agent_uuid_from_body_html(case["github_html"]) == case["expected"]


@pytest.mark.parametrize(
    "hidden",
    [
        "<del>\n\nUNITARES agent: {b}\n\n</del>",  # a struck-through paragraph
        "<b>\n\nUNITARES agent: {b}\n\n</b>",  # formatted, not a plain line
        # A table is a scope barrier: GitHub keeps the quote open past this
        # </blockquote>, so the paragraph renders inside the quote.
        "<blockquote><table></blockquote>\n\nUNITARES agent: {b}",
        # &#10; is a newline character, not a line break: one rendered line.
        "example&#10;UNITARES agent: {b}&#10;suffix",
        # HTML ends CDATA at the first >, so "suffix]]>" shows on the line.
        "UNITARES agent: {b}<![CDATA[>suffix]]>",
        "UNITARES agent: {b}\u2028x",  # a separator inside the line
    ],
)
def test_a_paragraph_inside_formatting_or_a_split_line_names_nobody(hidden):
    body = f"UNITARES agent: {_UUID_A}\n\n" + hidden.format(b=_UUID_B)
    assert footer_of(body) == _UUID_A


@pytest.mark.parametrize(
    "visible",
    [
        "UNITARES agent: {b}<!-- note -->",  # GitHub strips the comment
        "note <?pi?>\nUNITARES agent: {b}",
        "<div>\n\nUNITARES agent: {b}\n\n</div>",  # a plain container
        "text <del>struck\n\nUNITARES agent: {b}",  # the paragraph end closes <del>
        "<div><table>\n\nUNITARES agent: {b}\n\n</table></div>",  # moved out of the table
        "<blockquote><td></blockquote>\n\nUNITARES agent: {b}",  # a stray <td> is ignored
        # </table> closes the table with its cell, and then the quote can close.
        "<blockquote><table><tr><td>x</table></blockquote>\n\nUNITARES agent: {b}",
        "UNITARES agent: {b}\u2028",  # edge whitespace hides nothing
    ],
)
def test_a_comment_or_a_plain_container_does_not_hide_a_footer(visible):
    body = f"UNITARES agent: {_UUID_A}\n\n" + visible.format(b=_UUID_B)
    assert footer_of(body) == _UUID_B


def test_the_rendered_fixture_covers_every_case_the_old_scanner_got_wrong():
    bodies = set(_RENDERED)
    assert f"<pre>\nlog `</pre>` tail\n\n---\nUNITARES agent: {_UUID_A}\n" in bodies
    assert f"Write \\\\`<!--` literally.\n\n---\nUNITARES agent: {_UUID_A}\n" in bodies


@pytest.mark.parametrize(
    "html",
    [
        f"<p>UNITARES agent: {_UUID_A}</p><!-- x -->",  # GitHub strips comments
        f"<p>UNITARES agent: {_UUID_A}",  # never closed
        f"<div><p>UNITARES agent: {_UUID_A}</div></p>",  # misnested
        f"<details/><p>UNITARES agent: {_UUID_A}</p>",  # self-closing non-void
        f"<p>UNITARES agent: {_UUID_A}</br></p>",
        f"<!DOCTYPE html><p>UNITARES agent: {_UUID_A}</p>",
        f"<p>UNITARES agent: {_UUID_A}</p></span>",  # a stray end tag
    ],
)
def test_html_that_github_did_not_render_is_refused_not_guessed(html):
    from agents.github_observer import footer

    with pytest.raises(footer.UnrenderedHTML):
        ev.agent_uuid_from_body_html(html)


def test_unrendered_or_missing_body_html_fails_the_pull_request(pr_open):
    # Either is a failed read, never an unsigned pull request.
    for broken in (dict(pr_open, body_html="<p>UNITARES agent: x"), {k: v for k, v in pr_open.items() if k != "body_html"}):
        counts, events = cycle(FakeReader(pulls=[broken]))
        assert counts["prs_failed"] == 1 and counts["prs_unsigned"] == 0 and events == []


@pytest.mark.parametrize(
    ("tildes", "expected"),
    [
        # GFM strikes a run of one or two tildes, paired by equal length; a
        # run of three or more is literal (GitHub POST /markdown, 2026-11-17).
        ("text ~~~example\nUNITARES agent: {b}\nexample~~~", _UUID_B),
        ("a ~~~~x\nUNITARES agent: {b}\ny~~~~", _UUID_B),
        ("~~x\nUNITARES agent: {b}\ny~", _UUID_B),  # unequal runs do not pair
        ("~UNITARES agent: {b}~", _UUID_A),
        ("~~UNITARES agent: {b}~~", _UUID_A),
        ("x~y\nUNITARES agent: {b}\nz~w", _UUID_A),  # intraword, across lines
    ],
)
def test_strikethrough_follows_gfm_tilde_rules(tildes, expected):
    body = f"UNITARES agent: {_UUID_A}\n\n" + tildes.format(b=_UUID_B)
    assert footer_of(body) == expected


@pytest.mark.parametrize(
    ("after", "expected"),
    [
        # A block start tag ends the paragraph, so the text before it is a
        # line of its own (GitHub POST /markdown, 2026-11-17).
        ("UNITARES agent: {b}<hr>suffix", _UUID_B),
        ("UNITARES agent: {b}<div>suffix</div>", _UUID_B),
        ("note\nUNITARES agent: {b}<h2>h</h2>", _UUID_B),
        ("prefix<hr>UNITARES agent: {b}", _UUID_A),  # after it: not in a paragraph
        # Formatting open at the block carries on inside it: bold, not plain.
        ("<b>x<div>UNITARES agent: {b}</div></b>", _UUID_A),
        ("<b>x<div>\n\nUNITARES agent: {b}", _UUID_A),
        ("<del>x<div>\n\nUNITARES agent: {b}\n\n</div>", _UUID_B),  # del is not re-opened
    ],
)
def test_a_block_tag_ends_the_paragraph_it_interrupts(after, expected):
    body = f"UNITARES agent: {_UUID_A}\n\n" + after.format(b=_UUID_B)
    assert footer_of(body) == expected


@pytest.mark.parametrize(
    ("unclosed", "expected"),
    [
        # GitHub re-opens these around the next paragraph (bold, code, italic).
        ("text <b>bold", _UUID_A),
        ("text <code>c", _UUID_A),
        ("text <i>x<hr>", _UUID_A),
        # ...and closes these with their paragraph (GitHub POST /markdown, 2026-11-17).
        ('text <a href="https://example.com">l', _UUID_B),
        ("text <span>s", _UUID_B),
        ("text <sub>s", _UUID_B),
    ],
)
def test_formatting_left_open_carries_into_the_next_paragraph(unclosed, expected):
    body = f"UNITARES agent: {_UUID_A}\n\n{unclosed}\n\nUNITARES agent: {_UUID_B}\n"
    assert footer_of(body) == expected


@pytest.mark.parametrize(
    ("body_tail", "expected"),
    [
        # A carried <b> closes at its own end tag inside the quote; the quote
        # stays open around the footer (GitHub POST /markdown, 2026-11-17).
        ("text <b>x\n\n<blockquote>y</b>\n\nUNITARES agent: {b}", _UUID_A),
        # Its end tag ends the carried <b>, so the next line is plain.
        ("text <b>x\n\nx</b>\nUNITARES agent: {b}", _UUID_B),
        # ...even inside a table, where the open stack would block a close.
        ("text <b>x<hr><table></b></table>\n\nUNITARES agent: {b}", _UUID_B),
        # A <b> closed by its container's end tag is re-opened around later text.
        ("<div><b>x</div>\n\nUNITARES agent: {b}", _UUID_A),
        ("<div><del>x</div>\n\nUNITARES agent: {b}", _UUID_B),
    ],
)
def test_active_formatting_is_tracked_apart_from_open_elements(body_tail, expected):
    body = f"UNITARES agent: {_UUID_A}\n\n" + body_tail.format(b=_UUID_B)
    assert footer_of(body) == expected


@pytest.mark.parametrize(
    ("body_tail", "expected"),
    [
        # Formatting left open in a cell or caption ends with it; formatting
        # opened before the table carries past it (GitHub POST /markdown, 2026-11-17).
        ("<table><tr><td><b>x</td></tr></table>\n\nUNITARES agent: {b}", _UUID_B),
        ("<table><caption><i>c</caption><tr><td>y</td></tr></table>\n\nUNITARES agent: {b}", _UUID_B),
        ("text <b>x<table><tr><td>y</td></tr></table>\n\nUNITARES agent: {b}", _UUID_A),
        # A </b> inside the cell cannot end a <b> carried from before the table.
        ("text <b>x<table><tr><td></b>y</td></tr></table>\n\nUNITARES agent: {b}", _UUID_A),
    ],
)
def test_formatting_left_open_in_a_table_cell_stays_in_the_cell(body_tail, expected):
    body = f"UNITARES agent: {_UUID_A}\n\n" + body_tail.format(b=_UUID_B)
    assert footer_of(body) == expected


@pytest.mark.parametrize(
    ("body_tail", "expected"),
    [
        # Prose that reads as an unknown tag: GitHub drops the tag (#3245's
        # `<name>` left a hand-built tree open and its footer unread).
        ("Fixes List<T> handling.", _UUID_B),
        ("Text <bdi>x", _UUID_B),
        ("text <nobr>x\n\nx</nobr>\nUNITARES agent: {b}", _UUID_B),
        # GitHub moves content out of a table and closes open cells.
        ("<table><details>\n\nUNITARES agent: {b}\n\n</details></table>", _UUID_A),
        ("<table><b><tr><td>x</table>\n\nUNITARES agent: {b}", _UUID_A),
        ("<table><tr><td>a<td>b</td>\n\nUNITARES agent: {b}\n\n</table>", _UUID_B),
    ],
)
def test_github_resolves_unknown_tags_and_tables_before_the_footer_is_read(body_tail, expected):
    tail = body_tail.format(b=_UUID_B)
    if "UNITARES agent" not in tail:
        tail += f"\n\nUNITARES agent: {_UUID_B}"
    assert footer_of(f"UNITARES agent: {_UUID_A}\n\n{tail}\n") == expected




@pytest.mark.parametrize(
    ("line", "expected"),
    [
        (f"UNITARES agent: {_UUID_B}<img src=x>", _UUID_A),  # a void element on the line
        (f"UNITARES agent: {_UUID_B}<sub></sub>", _UUID_A),  # an empty element on the line
        (f"UNITARES agent: {_UUID_B}", _UUID_B),
    ],
)
def test_any_element_on_the_footer_line_makes_it_not_plain(line, expected):
    html = f"<p>UNITARES agent: {_UUID_A}</p>\n<p>{line}</p>"
    assert ev.agent_uuid_from_body_html(html) == expected


# --- live writer & main() live mode ---------------------------------------


def test_unitares_event_writer_posts_with_operator_header_and_no_redirect():
    import io as _io
    import urllib.error

    seen_headers: list[dict] = []
    seen_urls: list[str] = []

    class _CreatedResponse:
        status = 201

        def __init__(self, body=b'{"success": true, "event_id": "evt-1", "fingerprint": "1#1:opened"}'):
            self._body = body

        def read(self, n=-1):
            return self._body if n < 0 else self._body[:n]

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    def ok_opener(request, timeout=None):
        seen_urls.append(request.full_url)
        seen_headers.append(dict(request.header_items()))
        assert request.get_method() == "POST"
        payload = json.loads(request.data.decode("utf-8"))
        assert payload["producer"] == "github_observer"
        return _CreatedResponse()

    writer = obs.UnitaresEventWriter("http://127.0.0.1:8767/", "secret-op", opener=ok_opener)
    event = {"type": "github.pr_opened", "fingerprint": "1#1:opened", "agent_uuid": AGENT}
    assert writer.write(event) == "written"
    assert seen_urls == ["http://127.0.0.1:8767/v1/external/events"]
    lowered = {k.lower(): v for k, v in seen_headers[0].items()}
    assert lowered["x-unitares-operator"] == "secret-op"
    assert "authorization" not in lowered

    for code, expected in ((409, "duplicate"), (404, "unknown_agent"), (403, "unsent"), (500, "failed")):
        def err_opener(request, timeout=None, _code=code):
            raise urllib.error.HTTPError(request.full_url, _code, "err", {}, _io.BytesIO(b"secret"))

        w = obs.UnitaresEventWriter("http://127.0.0.1:8767", "secret-op", opener=err_opener)
        assert w.write(event) == expected

    def net_err_opener(request, timeout=None):
        raise TimeoutError("timed out")

    assert obs.UnitaresEventWriter("http://127.0.0.1:8767", "secret-op", opener=net_err_opener).write(event) == "failed"

    # Non-JSON 200 (e.g. HTML proxy fallback) or incomplete ack must fail rather than mark handled.
    class _FakeHttp200:
        status = 200

        def __init__(self, body: bytes):
            self._body = body

        def read(self, n=-1):
            return self._body if n < 0 else self._body[:n]

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    for bad_body in (
        b"<html>proxy fallback</html>",
        b'{"success": false, "event_id": "evt-1", "fingerprint": "1#1:opened"}',
        b'{"success": true, "fingerprint": "1#1:opened"}',
        b'{"success": true, "event_id": "evt-1", "fingerprint": "wrong-fp"}',
    ):
        assert obs.UnitaresEventWriter(
            "http://127.0.0.1:8767",
            "secret-op",
            opener=lambda req, timeout=None, _b=bad_body: _FakeHttp200(_b),
        ).write(event) == "failed"

    # Real _DEFAULT_OPENER must refuse redirects instead of forwarding X-Unitares-Operator.
    class RedirectHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:9/evil")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        real_writer = obs.UnitaresEventWriter(f"http://127.0.0.1:{server.server_port}", "secret-op")
        assert real_writer.write(event) == "failed"
    finally:
        server.shutdown()
        server.server_close()


def test_run_cycle_counts_duplicate_and_unknown_agent_separately():
    class MixedWriter:
        def __init__(self):
            self.n = 0

        def write(self, event):
            self.n += 1
            if self.n == 1:
                return "duplicate"
            if self.n == 2:
                return "unknown_agent"
            if self.n == 3:
                return "failed"
            return "written"

    marked: list[str] = []
    counts, _ = cycle(
        FakeReader(),
        writer=MixedWriter(),
        mark=lambda fp, t: marked.append(fp),
    )
    assert counts["events_known"] == 1
    assert counts["events_unknown_agent"] == 1
    assert counts["writes_failed"] == 1
    assert counts["events_new"] == 9
    assert len(marked) == 10  # 1 duplicate + 9 written; unknown_agent & failed not marked


def test_main_live_mode_persists_fingerprints_and_tracks_failures(tmp_path, monkeypatch, capsys):
    state = tmp_path / "live.sqlite3"
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("UNITARES_OPERATOR_TOKEN", "op-secret")
    monkeypatch.delenv("UNITARES_URL", raising=False)
    monkeypatch.setattr(obs, "GitHubReader", lambda client: FakeReader())

    posted: list[dict] = []

    class FakeWriter:
        def __init__(self, base_url, token):
            assert base_url == "http://127.0.0.1:8767"
            assert token == "op-secret"

        def write(self, event):
            posted.append(event)
            return "written"

    monkeypatch.setattr(obs, "UnitaresEventWriter", FakeWriter)
    args = ["--repo", REPO, "--state-path", str(state), "--trusted-app", f"{APP_ID}:{APP_ACTOR_ID}"]
    assert obs.main(args) == 0
    summary = json.loads(capsys.readouterr().err)
    assert summary["dry_run"] is False and summary["events_new"] == 12
    assert len(posted) == 12
    assert len(read_only_fingerprints(state)) == 12

    # Second run sees all 12 in durable store and writes nothing.
    posted.clear()
    assert obs.main(args) == 0
    summary2 = json.loads(capsys.readouterr().err)
    assert summary2["events_new"] == 0 and summary2["events_known"] == 12
    assert posted == []

    # Invalid --unitares-url exits 2; write failure exits 1.
    with pytest.raises(SystemExit):
        obs.main([*args, "--unitares-url", "ftp://bad.example"])

    class FailingWriter:
        def __init__(self, base_url, token):
            assert base_url == "https://gov.example"

        def write(self, event):
            return "failed"

    monkeypatch.setattr(obs, "UnitaresEventWriter", FailingWriter)
    assert obs.main([*args, "--state-path", str(tmp_path / "fail.sqlite3"), "--unitares-url", "https://gov.example"]) == 1


def test_permanent_refusals_classify_rejected_and_dry_run_ignores_unitares_url(tmp_path, monkeypatch, capsys):
    import io as _io
    import urllib.error

    event = {"type": "github.pr_opened", "fingerprint": "1#2:opened", "agent_uuid": AGENT}
    for code, body_bytes, expected in (
        (400, b'{"error": "bad payload"}', "rejected"),
        (413, b'{"error": "too big"}', "rejected"),
        (422, b'{"error": "observed_at outside accepted retention window"}', "rejected"),
        (422, b'{"error": "observed_at in the future"}', "future_timestamp"),
        (403, b'{"error": "untrusted pr_author"}', "untrusted_author"),
        (403, b'{"error": "operator credential required"}', "unsent"),
        (401, b'{"error": "unauthorized"}', "unsent"),
        (429, b'{"error": "slow down"}', "unsent"),
    ):
        def opener(request, timeout=None, _code=code, _body=body_bytes):
            raise urllib.error.HTTPError(request.full_url, _code, "err", {}, _io.BytesIO(_body))

        assert obs.UnitaresEventWriter("http://127.0.0.1:8767", "op", opener=opener).write(event) == expected

    class UntrustedAuthorWriter:
        def __init__(self, base_url, token):
            pass

        def write(self, event):
            return "untrusted_author"

    class FutureTimestampWriter:
        def __init__(self, base_url, token):
            pass

        def write(self, event):
            return "future_timestamp"

    class UnknownAgentWriter:
        def __init__(self, base_url, token):
            pass

        def write(self, event):
            return "unknown_agent"

    class RejectingWriter:
        def __init__(self, base_url, token):
            pass

        def write(self, event):
            return "rejected"

    state = tmp_path / "rejected.sqlite3"
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("UNITARES_OPERATOR_TOKEN", "op-secret")
    monkeypatch.setenv("UNITARES_URL", "not-a-valid-url")
    monkeypatch.setattr(obs, "GitHubReader", lambda client: FakeReader())

    # --dry-run must ignore invalid UNITARES_URL and return 0.
    assert obs.main(["--repo", REPO, "--state-path", str(state), "--trusted-app", f"{APP_ID}:{APP_ACTOR_ID}", "--dry-run"]) == 0
    _ = capsys.readouterr()

    # 403 untrusted pr_author keeps fingerprints unmarked and exits 1 to surface config mismatch.
    monkeypatch.setattr(obs, "UnitaresEventWriter", UntrustedAuthorWriter)
    assert obs.main([
        "--repo", REPO,
        "--state-path", str(state),
        "--trusted-app", f"{APP_ID}:{APP_ACTOR_ID}",
        "--unitares-url", "http://127.0.0.1:8767",
    ]) == 1
    untrusted_summary = json.loads(capsys.readouterr().err)
    assert untrusted_summary["events_untrusted_author"] == 12
    assert untrusted_summary["writes_failed"] == 0
    assert len(read_only_fingerprints(state)) == 0

    # Transient future_timestamp (clock skew) keeps fingerprints unmarked and exits 1.
    monkeypatch.setattr(obs, "UnitaresEventWriter", FutureTimestampWriter)
    assert obs.main([
        "--repo", REPO,
        "--state-path", str(state),
        "--trusted-app", f"{APP_ID}:{APP_ACTOR_ID}",
        "--unitares-url", "http://127.0.0.1:8767",
    ]) == 1
    future_summary = json.loads(capsys.readouterr().err)
    assert future_summary["events_future"] == 12
    assert future_summary["writes_failed"] == 0
    assert len(read_only_fingerprints(state)) == 0

    # Unknown agent_uuid leaves fingerprints unmarked and exits 1 to expose bad subject attribution.
    monkeypatch.setattr(obs, "UnitaresEventWriter", UnknownAgentWriter)
    assert obs.main([
        "--repo", REPO,
        "--state-path", str(state),
        "--trusted-app", f"{APP_ID}:{APP_ACTOR_ID}",
        "--unitares-url", "http://127.0.0.1:8767",
    ]) == 1
    unknown_summary = json.loads(capsys.readouterr().err)
    assert unknown_summary["events_unknown_agent"] == 12
    assert unknown_summary["writes_failed"] == 0
    assert len(read_only_fingerprints(state)) == 0

    # Permanent 400/413/stale-422 refusals mark fingerprints once and exit 0.
    monkeypatch.setattr(obs, "UnitaresEventWriter", RejectingWriter)
    assert obs.main([
        "--repo", REPO,
        "--state-path", str(state),
        "--trusted-app", f"{APP_ID}:{APP_ACTOR_ID}",
        "--unitares-url", "http://127.0.0.1:8767",
    ]) == 0
    summary = json.loads(capsys.readouterr().err)
    assert summary["events_rejected"] == 12
    assert summary["writes_failed"] == 0
    assert len(read_only_fingerprints(state)) == 12


def test_writer_handles_incomplete_read_in_http_error_body():
    import urllib.error

    class CutOffBody:
        def read(self, _amt=None):
            raise http.client.IncompleteRead(b'{"error":')

        def close(self):
            pass

    event = {"type": "github.pr_opened", "fingerprint": "1#2:opened", "agent_uuid": AGENT}
    for code, expected in ((422, "failed"), (403, "unsent")):
        def opener(request, timeout=None, _code=code):
            raise urllib.error.HTTPError(request.full_url, _code, "err", {}, CutOffBody())

        assert obs.UnitaresEventWriter("http://127.0.0.1:8767", "op", opener=opener).write(event) == expected



# --- graded outcomes (--record-outcomes, proposal section 6b) --------------

from agents.github_observer import outcomes as oc  # noqa: E402
from agents.github_observer.store import FingerprintStore  # noqa: E402

class _Outcomes:
    """Records the outcome bodies it is asked to post; answers ``result``."""

    def __init__(self, result="written"):
        self.result, self.posted = result, []

    def write(self, payload):
        self.posted.append(payload)
        return self.result


class _Answers:
    """An event writer that answers every event the same way."""

    def __init__(self, result):
        self.result, self.events = result, []

    def write(self, event):
        self.events.append(event)
        return self.result


def outcome_cycle(reader, *, writer=None, outcome_writer=None, store=None):
    """One poll whose events and outcome keys share one store, as in a live run."""
    store = oc.MemoryPendingStore() if store is None else store
    out = io.StringIO()
    queue = oc.OutcomeQueue(store, outcome_writer) if outcome_writer is not None else None
    counts = obs.run_cycle(
        reader,
        [REPO],
        writer or obs.DryRunWriter(out),
        seen=store.has,
        mark=store.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        outcomes=queue,
    )
    return counts, store


def _merge_event(agent=AGENT, fingerprint="1#2:state:7"):
    return {
        "type": "github.pr_merged",
        "agent_uuid": agent,
        "fingerprint": fingerprint,
        "repo": REPO,
        "pr": 2,
        "merge_commit_sha": "m1",
        "head_sha_at_observation": "h1",
        "observed_at": "2026-11-19T00:00:00+00:00",
        "pr_author": {"association": "OWNER"},
    }


def test_only_a_merge_grades_as_an_outcome():
    base = {"agent_uuid": AGENT, "fingerprint": "1#1:x"}
    assert oc.outcome_type_for({**base, "type": "github.pr_merged"}) == "task_completed"
    # CI stays a timeline event: a red run on an open pull request is the
    # process working, and a close is as often a supersede as a failure.
    for kind, conclusion in (
        ("github.ci_result", "success"),
        ("github.ci_result", "failure"),
        ("github.ci_result", "timed_out"),
        ("github.ci_result", "cancelled"),
        ("github.pr_closed", None),
        ("github.pr_opened", None),
        ("github.pr_reopened", None),
        ("github.review_record", None),
        ("github.claim_checked", "open"),
        ("github.claim_checked", "closed"),
    ):
        event = {**base, "type": kind, "conclusion": conclusion, "status": conclusion}
        assert oc.outcome_type_for(event) is None and oc.outcome_payload(event) is None


def test_an_outcome_is_external_signal_for_the_footer_agent_with_no_invented_confidence():
    payload = oc.outcome_payload(_merge_event())
    assert payload["agent_uuid"] == AGENT
    assert payload["outcome_type"] == "task_completed"
    assert payload["verification_source"] == "external_signal"
    # The observer has no prediction: the server marks the row calibration_excluded.
    assert not {"confidence", "prediction_id", "is_bad", "outcome_score"} & set(payload)
    detail = payload["detail"]
    assert detail["producer"] == "github_observer"
    assert detail["github_event_fingerprint"] == "1#2:state:7"
    assert detail["merge_commit_sha"] == "m1" and detail["pr"] == 2
    # Nothing in the detail claims provenance the server would have to strip.
    assert not {"verification_source", "verified", "corroboration_grade", "evidence_weight"} & set(detail)
    assert "pr_author" not in detail


def test_without_the_flag_a_poll_posts_no_outcomes():
    counts, store = outcome_cycle(FakeReader())
    assert counts["outcomes_written"] == 0
    assert store.accepted_pending() == []


def test_a_poll_posts_the_merge_once_and_a_second_poll_posts_nothing():
    writer = _Outcomes()
    counts, store = outcome_cycle(FakeReader(), outcome_writer=writer)
    # The recorded pull requests hold one merge; their CI runs grade as nothing.
    assert [p["outcome_type"] for p in writer.posted] == ["task_completed"]
    assert writer.posted[0]["agent_uuid"] == AGENT
    assert counts["outcomes_written"] == 1 and counts["events_new"] == 12
    assert store.accepted_pending() == []

    again = _Outcomes()
    second, _ = outcome_cycle(FakeReader(), outcome_writer=again, store=store)
    assert again.posted == [] and second["outcomes_written"] == 0


def test_an_event_the_route_refused_posts_no_outcome_and_queues_nothing():
    # The route checks the subject uuid and the PR author before its dedup;
    # an outcome follows only an event it stored, so it inherits both checks.
    for refusal in ("unknown_agent", "untrusted_author", "future_timestamp", "rejected", "unsent"):
        writer = _Outcomes()
        _, store = outcome_cycle(FakeReader(), writer=_Answers(refusal), outcome_writer=writer)
        assert writer.posted == [], refusal
        assert store._pending == {}, refusal


def test_a_409_for_an_event_this_store_never_queued_records_no_outcome():
    # Another writer stored it, or it was stored before the flag was on: the
    # observer cannot tell what the stored event says, so it grades nothing.
    writer = _Outcomes()
    counts, store = outcome_cycle(FakeReader(), writer=_Answers("duplicate"), outcome_writer=writer)
    assert writer.posted == [] and counts["events_known"] == 12
    assert store._pending == {}


def test_a_lost_event_answer_keeps_the_outcome_queued_until_the_route_answers():
    writer = _Outcomes()
    counts, store = outcome_cycle(FakeReader(), writer=_Answers("failed"), outcome_writer=writer)
    assert writer.posted == [] and counts["writes_failed"] == 12
    assert [s for s in (store.pending_state(k) for k in store._pending)] == ["queued"]

    # Next poll the route says it already has the event: our earlier attempt
    # landed, so the queued outcome goes out.
    second, store = outcome_cycle(FakeReader(), writer=_Answers("duplicate"), outcome_writer=writer, store=store)
    assert [p["outcome_type"] for p in writer.posted] == ["task_completed"]
    assert second["outcomes_written"] == 1 and store._pending == {}


def test_a_409_releases_the_body_of_the_attempt_that_landed_not_an_edited_footer():
    store, writer = oc.MemoryPendingStore(), _Outcomes()
    queue = oc.OutcomeQueue(store, writer)
    first = queue.before_event(_merge_event(agent="agent-before-edit"))
    queue.after_event(first, "failed")
    # The footer is edited before the retry; the fingerprint is the same fact.
    second = queue.before_event(_merge_event(agent="agent-after-edit"))
    queue.after_event(second, "duplicate")
    counts = dict.fromkeys(obs.COUNTS, 0)
    queue.flush(counts)
    assert [p["agent_uuid"] for p in writer.posted] == ["agent-before-edit"]


def test_a_201_releases_the_body_the_server_just_stored():
    store, writer = oc.MemoryPendingStore(), _Outcomes()
    queue = oc.OutcomeQueue(store, writer)
    queue.after_event(queue.before_event(_merge_event(agent="agent-before-edit")), "failed")
    # The earlier attempt never landed; this one does, with the edited footer.
    queue.after_event(queue.before_event(_merge_event(agent="agent-after-edit")), "written")
    queue.flush(dict.fromkeys(obs.COUNTS, 0))
    assert [p["agent_uuid"] for p in writer.posted] == ["agent-after-edit"]


def _drive(queue, *steps):
    """Run (agent, event-route answer) attempts for one merge, then flush."""
    for agent, answer in steps:
        queue.after_event(queue.before_event(_merge_event(agent=agent)), answer)
    counts = dict.fromkeys(obs.COUNTS, 0)
    queue.flush(counts)
    return counts


def test_an_attempt_that_sent_nothing_leaves_no_claim_on_a_later_409():
    # A credential or rate-limit refusal, or no connection, stored nothing. If
    # the merge was stored by another writer, the next 409 is not ours.
    store, writer = oc.MemoryPendingStore(), _Outcomes()
    counts = _drive(oc.OutcomeQueue(store, writer), (AGENT, "unsent"), (AGENT, "duplicate"))
    assert writer.posted == [] and store._pending == {}
    assert counts["outcomes_written"] == 0


def test_an_unsent_attempt_does_not_pin_its_footer_on_later_attempts():
    # Poll 1 never reached the server; the footer is edited; poll 2 lands with
    # its answer lost; poll 3 gets the 409 for poll 2's event.
    store, writer = oc.MemoryPendingStore(), _Outcomes()
    _drive(
        oc.OutcomeQueue(store, writer),
        ("agent-before-edit", "unsent"),
        ("agent-after-edit", "failed"),
        ("agent-after-edit", "duplicate"),
    )
    assert [p["agent_uuid"] for p in writer.posted] == ["agent-after-edit"]


def test_two_unanswered_attempts_with_different_footers_record_nothing_on_a_409():
    # Either may be the one the server stored: no guess, and it is counted.
    store, writer = oc.MemoryPendingStore(), _Outcomes()
    queue = oc.OutcomeQueue(store, writer)
    counts = _drive(queue, ("agent-before-edit", "failed"), ("agent-after-edit", "failed"))
    assert counts["outcomes_ambiguous"] == 0 and writer.posted == []
    settled = _drive(queue, ("agent-after-edit", "duplicate"))
    assert writer.posted == [] and settled["outcomes_ambiguous"] == 1
    assert store._pending == {}
    assert _drive(queue, ("agent-after-edit", "duplicate"))["outcomes_ambiguous"] == 0


def test_a_201_after_two_unanswered_attempts_with_different_footers_releases_it():
    # The 201 shows neither earlier attempt stored the event: grade it as posted.
    store, writer = oc.MemoryPendingStore(), _Outcomes()
    counts = _drive(
        oc.OutcomeQueue(store, writer),
        ("agent-before-edit", "failed"),
        ("agent-after-edit", "failed"),
        ("agent-third", "failed"),
        ("agent-after-edit", "written"),
    )
    assert [p["agent_uuid"] for p in writer.posted] == ["agent-after-edit"]
    assert counts["outcomes_ambiguous"] == 0 and store._pending == {}


@pytest.mark.parametrize("answer", ["unknown_agent", "untrusted_author", "future_timestamp", "unsent"])
def test_a_retried_refusal_keeps_the_ambiguity_marker(answer):
    store, writer = oc.MemoryPendingStore(), _Outcomes()
    counts = _drive(
        oc.OutcomeQueue(store, writer),
        ("agent-before-edit", "failed"),
        ("agent-after-edit", "failed"),
        ("agent-after-edit", answer),
        ("agent-after-edit", "duplicate"),
    )
    assert writer.posted == [] and counts["outcomes_ambiguous"] == 1


def test_two_unanswered_attempts_with_the_same_footer_still_release_on_409():
    store, writer = oc.MemoryPendingStore(), _Outcomes()
    counts = _drive(oc.OutcomeQueue(store, writer), (AGENT, "failed"), (AGENT, "failed"), (AGENT, "duplicate"))
    assert [p["agent_uuid"] for p in writer.posted] == [AGENT]
    assert counts["outcomes_ambiguous"] == 0


@pytest.mark.parametrize("answer", ["unknown_agent", "untrusted_author", "future_timestamp", "unsent"])
def test_a_retried_refusal_keeps_an_earlier_unanswered_attempt_queued(answer):
    # Poll 1 stored the merge and lost its answer. Poll 2 is refused before the
    # route's dedup (a footer typo, clock skew, an allowlist slip). Poll 3's
    # 409 is poll 1's event, so its outcome must still be there.
    store, writer = oc.MemoryPendingStore(), _Outcomes()
    _drive(
        oc.OutcomeQueue(store, writer),
        ("agent-first", "failed"),
        ("agent-typo", answer),
        ("agent-first", "duplicate"),
    )
    assert [p["agent_uuid"] for p in writer.posted] == ["agent-first"]


def test_a_final_rejection_drops_an_earlier_queued_outcome():
    # The observer marks a rejected event and never sends it again.
    store, writer = oc.MemoryPendingStore(), _Outcomes()
    _drive(oc.OutcomeQueue(store, writer), (AGENT, "failed"), (AGENT, "rejected"))
    assert writer.posted == [] and store._pending == {}


def test_the_event_writer_tells_a_write_that_sent_nothing_from_a_lost_answer():
    import urllib.error

    event = {"type": "github.pr_merged", "fingerprint": "1#2:state:7", "agent_uuid": AGENT}

    def raising(exc):
        def opener(request, timeout=None):
            raise exc
        return obs.UnitaresEventWriter("http://127.0.0.1:8767", "op", opener=opener)

    assert raising(ConnectionRefusedError()).write(event) == "unsent"
    assert raising(urllib.error.URLError(ConnectionRefusedError())).write(event) == "unsent"
    assert raising(urllib.error.URLError(socket.gaierror())).write(event) == "unsent"
    # These may have committed before the answer was lost.
    assert raising(TimeoutError()).write(event) == "failed"
    assert raising(ConnectionResetError()).write(event) == "failed"
    assert raising(urllib.error.URLError(TimeoutError())).write(event) == "failed"


def test_a_failed_outcome_is_retried_from_the_queue_on_later_polls():
    failing = _Outcomes("failed")
    counts, store = outcome_cycle(FakeReader(), outcome_writer=failing)
    assert counts["outcomes_failed"] == 1 and counts["events_new"] == 12
    # The event itself is stored and marked; only the outcome waits.
    assert len(store.accepted_pending()) == 1

    # A later poll sends it even though GitHub no longer lists the pull request.
    retry = _Outcomes()
    second, store = outcome_cycle(FakeReader(pulls=[]), outcome_writer=retry, store=store)
    assert [p["outcome_type"] for p in retry.posted] == ["task_completed"]
    assert second["outcomes_written"] == 1 and store.accepted_pending() == []


def test_a_rejected_outcome_is_marked_counted_and_not_posted_again():
    rejecting = _Outcomes("rejected")
    counts, store = outcome_cycle(FakeReader(), outcome_writer=rejecting)
    assert counts["outcomes_rejected"] == 1 and counts["outcomes_failed"] == 0
    again = _Outcomes()
    outcome_cycle(FakeReader(), outcome_writer=again, store=store)
    assert again.posted == []


def test_queued_outcomes_survive_a_restart_in_the_fingerprint_store(tmp_path):
    path = tmp_path / "emitted.sqlite3"
    store = FingerprintStore(path)
    counts, _ = outcome_cycle(FakeReader(), outcome_writer=_Outcomes("failed"), store=store)
    assert counts["outcomes_failed"] == 1
    store.close()

    reopened = FingerprintStore(path)
    retry = _Outcomes()
    second, _ = outcome_cycle(FakeReader(), outcome_writer=retry, store=reopened)
    assert [p["outcome_type"] for p in retry.posted] == ["task_completed"]
    assert second["events_known"] == 12 and reopened.accepted_pending() == []
    reopened.close()


def test_the_outcome_writer_posts_to_the_harness_route_with_the_operator_header():
    import io as _io
    import urllib.error

    seen: list = []

    class _Ack:
        status = 201

        def __init__(self, body):
            self._body = body

        def read(self, n=-1):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    payload = oc.outcome_payload(_merge_event())

    def ok(request, timeout=None):
        seen.append(request)
        body = json.loads(request.data)
        return _Ack(json.dumps({"success": True, "outcome_id": "o1", "agent_uuid": body["agent_uuid"], "outcome_type": body["outcome_type"]}).encode())

    writer = oc.UnitaresOutcomeWriter("http://127.0.0.1:8767/", "secret-op", opener=ok)
    assert writer.write(payload) == "written"
    request = seen[0]
    assert request.full_url == "http://127.0.0.1:8767/v1/harness/outcome"
    assert request.get_method() == "POST"
    headers = {k.lower(): v for k, v in request.header_items()}
    assert headers["x-unitares-operator"] == "secret-op" and "authorization" not in headers
    assert json.loads(request.data) == payload

    def acks(body):
        return lambda request, timeout=None: _Ack(body)

    # An ack for another agent or type, or one without an id, is not a write.
    assert oc.UnitaresOutcomeWriter("http://h", "t", opener=acks(json.dumps({"success": True, "outcome_id": "o", "agent_uuid": "other", "outcome_type": "task_completed"}).encode())).write(payload) == "failed"
    assert oc.UnitaresOutcomeWriter("http://h", "t", opener=acks(json.dumps({"success": True, "agent_uuid": AGENT, "outcome_type": "task_completed"}).encode())).write(payload) == "failed"
    assert oc.UnitaresOutcomeWriter("http://h", "t", opener=acks(b"<html>")).write(payload) == "failed"

    for code, expected in ((400, "rejected"), (422, "rejected"), (401, "failed"), (403, "failed"), (404, "failed"), (500, "failed")):
        def err(request, timeout=None, _code=code):
            raise urllib.error.HTTPError(request.full_url, _code, "err", {}, _io.BytesIO(b"{}"))

        assert oc.UnitaresOutcomeWriter("http://h", "t", opener=err).write(payload) == expected

    def down(request, timeout=None):
        raise TimeoutError("timed out")

    assert oc.UnitaresOutcomeWriter("http://h", "t", opener=down).write(payload) == "failed"


def test_the_dry_run_with_the_flag_prints_the_merge_outcome_and_writes_nothing(tmp_path, monkeypatch, capsys):
    state = tmp_path / "emitted.sqlite3"
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.delenv("GITHUB_OBSERVER_TRUSTED_APPS", raising=False)
    monkeypatch.setattr(obs, "GitHubReader", lambda client: FakeReader())
    args = ["--repo", REPO, "--state-path", str(state), "--trusted-app", f"{APP_ID}:{APP_ACTOR_ID}", "--dry-run"]

    assert obs.main(args) == 0
    plain = capsys.readouterr().out.splitlines()
    assert not any("outcome" in json.loads(line) for line in plain)

    assert obs.main([*args, "--record-outcomes"]) == 0
    captured = capsys.readouterr()
    lines = [json.loads(line) for line in captured.out.splitlines()]
    outcomes = [line["outcome"] for line in lines if "outcome" in line]
    assert [o["outcome_type"] for o in outcomes] == ["task_completed"] and len(lines) == 13
    assert json.loads(captured.err)["outcomes_written"] == 1
    assert not state.exists()


def test_the_dry_run_shows_outcomes_a_live_store_still_owes(tmp_path, monkeypatch, capsys):
    # A live poll stored the merge but could not deliver its outcome; the next
    # live poll will send it, so the dry run must show it too.
    state = tmp_path / "emitted.sqlite3"
    live = FingerprintStore(state)
    payload = oc.outcome_payload(_merge_event())
    live.put_pending(oc.outcome_key(_merge_event()), payload, accepted=True)
    live.put_pending("outcome:still-waiting", {**payload, "agent_uuid": "other"}, accepted=False)
    live.close()
    before = state.read_bytes()

    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.delenv("GITHUB_OBSERVER_TRUSTED_APPS", raising=False)
    monkeypatch.setattr(obs, "GitHubReader", lambda client: FakeReader(pulls=[]))
    args = ["--repo", REPO, "--state-path", str(state), "--trusted-app", f"{APP_ID}:{APP_ACTOR_ID}"]
    assert obs.main([*args, "--dry-run", "--record-outcomes"]) == 0
    captured = capsys.readouterr()
    outcomes = [json.loads(line)["outcome"] for line in captured.out.splitlines()]
    assert outcomes == [payload]
    assert json.loads(captured.err)["outcomes_written"] == 1
    assert state.read_bytes() == before


def test_the_dry_run_reads_a_store_made_before_the_outcome_queue(tmp_path):
    import sqlite3 as _sqlite3

    state = tmp_path / "old.sqlite3"
    db = _sqlite3.connect(state)
    db.execute("CREATE TABLE emitted (fingerprint TEXT PRIMARY KEY, event_type TEXT NOT NULL, recorded_at TEXT NOT NULL)")
    db.commit()
    db.close()
    assert read_only_pending(state) == [] and read_only_pending(tmp_path / "missing") == []


def test_an_ambiguous_outcome_fails_the_poll(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("UNITARES_OPERATOR_TOKEN", "op")
    monkeypatch.delenv("GITHUB_OBSERVER_TRUSTED_APPS", raising=False)
    state = tmp_path / "s.sqlite3"
    live = FingerprintStore(state)
    # An earlier attempt for the recorded merge, with another footer, lost its answer.
    found = _Outcomes()
    outcome_cycle(FakeReader(), outcome_writer=found)
    merge = {**_merge_event(agent="agent-before-edit"), "fingerprint": found.posted[0]["detail"]["github_event_fingerprint"]}
    live.put_pending(oc.outcome_key(merge), oc.outcome_payload(merge), accepted=False)
    live.close()
    monkeypatch.setattr(obs, "GitHubReader", lambda client: FakeReader())
    monkeypatch.setattr(obs, "UnitaresOutcomeWriter", lambda *a, **k: _Outcomes())
    args = ["--repo", REPO, "--state-path", str(state), "--trusted-app", f"{APP_ID}:{APP_ACTOR_ID}"]
    # This poll's attempt, with the recorded footer, loses its answer too.
    monkeypatch.setattr(obs, "UnitaresEventWriter", lambda *a, **k: _Answers("failed"))
    obs.main([*args, "--record-outcomes"])
    assert json.loads(capsys.readouterr().err)["outcomes_ambiguous"] == 0
    # The next answer is a 409: one of the two was stored, and nobody knows which.
    monkeypatch.setattr(obs, "UnitaresEventWriter", lambda *a, **k: _Answers("duplicate"))
    assert obs.main([*args, "--record-outcomes"]) == 1
    assert json.loads(capsys.readouterr().err)["outcomes_ambiguous"] == 1


@pytest.mark.parametrize("result,count", [("failed", "outcomes_failed"), ("rejected", "outcomes_rejected")])
def test_a_poll_whose_outcome_failed_or_was_refused_exits_nonzero(tmp_path, monkeypatch, capsys, result, count):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("UNITARES_OPERATOR_TOKEN", "op")
    monkeypatch.delenv("GITHUB_OBSERVER_TRUSTED_APPS", raising=False)
    monkeypatch.setattr(obs, "GitHubReader", lambda client: FakeReader())
    monkeypatch.setattr(obs, "UnitaresEventWriter", lambda *a, **k: _Answers("written"))
    monkeypatch.setattr(obs, "UnitaresOutcomeWriter", lambda *a, **k: _Outcomes(result))
    args = ["--repo", REPO, "--state-path", str(tmp_path / "s.sqlite3"), "--trusted-app", f"{APP_ID}:{APP_ACTOR_ID}"]
    assert obs.main([*args, "--record-outcomes"]) == 1
    assert json.loads(capsys.readouterr().err)[count] == 1


# --- Stage 2: github.claim_checked -----------------------------------------


class _StaticTimelineReader:
    def __init__(self, by_agent: dict[str, list[dict]]):
        self._by_agent = by_agent
        self.calls: list[tuple[str, int]] = []

    def checkins(self, agent_uuid: str, *, hours: int = 168) -> list[dict]:
        self.calls.append((agent_uuid, hours))
        return copy.deepcopy(self._by_agent.get(agent_uuid, []))


def _checkin(
    state_id: int,
    ts: str,
    excerpt: str | None,
    *,
    agent_id: str = AGENT,
    authored_by: str = "agent",
    epistemic_class: str = "agent_report",
) -> dict:
    return {
        "kind": "checkin",
        "state_id": state_id,
        "ts": ts,
        "agent_id": agent_id,
        "authored_by": authored_by,
        "epistemic_class": epistemic_class,
        "action": "proceed",
        "verdict": "safe",
        "risk_score": 0.12,
        "report_excerpt": excerpt,
    }


@pytest.mark.parametrize(
    "excerpt",
    [
        "Ready to merge; tests green.",
        "All 505 tests passed.",
        "pytest and mix test are green; opening PR",
        "0 failing tests; ready for review.",
        "No test failures on branch.",
        "CI checks passing, ready to ship",
        "Fixed the failing smoke test; all tests pass now.",
        "Build succeeded and suite clean",
        "505 passed, 0 failed, CI green",
        "140 passed, 0 skipped, CI green",
        "505 passed, 0 failed",
        "Added tests for failed logins; all tests pass.",
        "Added handling for HTTP 500 errors; all tests pass.",
        "No changes except docs; all tests passed.",
        "The previously failing tests now pass.",
        "Tests failed before the fix; all tests pass now.",
        "Smoke test failed on run 1; all tests pass now.",
        "No regressions, all tests pass.",
        "No regressions and all tests pass.",
        "505/505 tests passed.",
    ],
)
def test_is_success_claim_matches_positive_agent_claims(excerpt):
    assert ev.is_success_claim(excerpt) is True


@pytest.mark.parametrize(
    "excerpt",
    [
        None,
        "",
        "Opened PR #3259.",
        "Added 12 unit tests for the observer.",
        "Added tests for clean shutdown.",
        "Added tests for passing args through the proxy.",
        "Added tests that pass args through the proxy.",
        "Added a script for clean builds.",
        "Added badge rendering for green checks.",
        "The parser now raises no errors on empty input.",
        "Tests cannot pass on this branch.",
        "None of the tests passed.",
        "Only 480 of 505 tests passed.",
        "480/505 tests passed.",
        "Tests will pass after the next push.",
        "CI might pass now.",
        "All tests green; tests/test_x.py fails",
        "All tests passed on Python 3.14 except test_foo",
        "CI is failing; unit tests pass now.",
        "CI is failing; all tests pass now.",
        "CI failed; unit tests pass now.",
        "504 tests passed, 1 failed",
        "504 tests passed, 1 failed, fixing now",
        "Unit tests pass, lint failed, fixing now",
        "Unit tests pass, lint failed, will address",
        "Before merge, lint failed and unit tests pass",
        "pytest: 504 passed, 1 failed",
        "Tests pass, lint failed",
        "All tests passed except test_foo",
        "Tests pass invalid headers to the endpoint.",
        "Tests clean up temp directories.",
        "No tests, builds, or checks passed.",
        "Tests failed on smoke job.",
        "Tests did not pass.",
        "Tests aren't green yet.",
        "CI is not passing.",
        "Not ready to merge.",
        "0 tests passed.",
        "No tests passed.",
        "Unit tests passed, but smoke test failed.",
        "Waiting for CI to pass.",
        "Will mark ready to merge once tests pass.",
        "If tests pass we can queue it.",
        "Make tests pass under Python 3.14.",
    ],
)
def test_is_success_claim_excludes_negations_conditionals_and_non_claims(excerpt):
    assert ev.is_success_claim(excerpt) is False


def test_hook_substrate_rows_are_never_treated_as_agent_claims(pr_open):
    # All 44 hook rows in §1's motivating session were substrate_interpretation;
    # none may ever open or close a claim_checked event.
    hook_rows = [
        _checkin(
            10,
            "2026-11-14T00:30:00Z",
            "Ready to merge; all tests passed.",
            authored_by="substrate",
            epistemic_class="substrate_interpretation",
        ),
        _checkin(
            11,
            "2026-11-14T00:31:00Z",
            "All tests green.",
            authored_by="substrate",
            epistemic_class="substrate_observation",
        ),
        _checkin(
            12,
            "2026-11-14T00:32:00Z",
            "All tests green.",
            authored_by="unknown",
            epistemic_class="agent_report",
        ),
        _checkin(
            13,
            "2026-11-14T00:32:30Z",
            "All tests green.",
            agent_id="11111111-1111-4111-8111-111111111111",
        ),
        {**_checkin(14, "2026-11-14T00:32:45Z", "All tests green."), "state_id": True},
    ]
    tl = _StaticTimelineReader({AGENT: hook_rows})
    out = io.StringIO()
    obs.run_cycle(
        FakeReader(pulls=[pr_open]),
        [REPO],
        obs.DryRunWriter(out),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl,
    )
    emitted = [json.loads(line) for line in out.getvalue().splitlines()]
    assert not [e for e in emitted if e["type"] == "github.claim_checked"]


def test_agreeing_claim_and_passing_ci_emits_nothing(pr_open):
    # On recorded PR #3259, head 7d51a443... passed Review Gate (01:16:46Z),
    # CodeQL (01:16:53Z), and Tests (01:25:36Z).
    tl = _StaticTimelineReader(
        {AGENT: [_checkin(50, "2026-11-14T01:15:00+00:00", "Ready to merge; tests green.")]}
    )
    out = io.StringIO()
    obs.run_cycle(
        FakeReader(pulls=[pr_open]),
        [REPO],
        obs.DryRunWriter(out),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl,
    )
    emitted = [json.loads(line) for line in out.getvalue().splitlines()]
    assert not [e for e in emitted if e["type"] == "github.claim_checked"]


def test_disagreeing_claim_opens_ignoring_cancelled_and_closes_when_later_head_passes(pr_open):
    # Recorded PR #3259 has:
    # - head 262a42ab: Review Gate cancelled at 00:33:42Z, Tests failure at 00:42:18Z
    # - head 7d51a443: Review Gate success at 01:16:46Z, CodeQL success at 01:16:53Z,
    #                  Tests success at 01:25:36Z
    tl = _StaticTimelineReader(
        {AGENT: [_checkin(41, "2026-11-14T00:30:00+00:00", "All tests passed; PR ready for review.")]}
    )
    out = io.StringIO()
    obs.run_cycle(
        FakeReader(pulls=[pr_open]),
        [REPO],
        obs.DryRunWriter(out),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl,
    )
    claims = [
        json.loads(line)
        for line in out.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert len(claims) == 2
    opened, closed = claims
    assert opened["fingerprint"] == f"{RID}#3259:claim:41:open"
    assert opened["status"] == "open" and opened["closed_by"] is None
    assert opened["checkin_state_id"] == 41
    assert opened["ci_conclusion"] == "failure"
    assert opened["workflow"] == "Tests"
    assert opened["head_sha"].startswith("262a42ab")
    assert opened["observed_at"] == "2026-11-14T00:42:18Z"

    assert closed["fingerprint"] == f"{RID}#3259:claim:41:closed"
    assert closed["status"] == "closed" and closed["closed_by"] == "ci_passed"
    assert closed["head_sha"] == HEAD
    assert closed["observed_at"] == "2026-11-14T01:25:36Z"


def test_fast_passing_workflow_does_not_mask_slow_failing_workflow_or_prematurely_close(pr_open):
    # Multi-workflow commit: Review Gate passes quickly at 01:16:46Z, while Tests on
    # the SAME head fails at 01:25:36Z (or is still in_progress on an intermediate poll).
    class MultiWorkflowFailReader(FakeReader):
        def workflow_runs(self, repo, branch):
            runs = super().workflow_runs(repo, branch)
            # Flip Tests on current HEAD (01:25:36Z) to failure while Review Gate (01:16:46Z)
            # and CodeQL check (01:16:53Z) stay success.
            runs[0] = dict(runs[0], conclusion="failure")
            return runs

    tl = _StaticTimelineReader(
        {AGENT: [_checkin(77, "2026-11-14T01:15:00Z", "All tests green; ready to merge.")]}
    )
    out = io.StringIO()
    obs.run_cycle(
        MultiWorkflowFailReader(pulls=[pr_open]),
        [REPO],
        obs.DryRunWriter(out),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl,
    )
    claims = [
        json.loads(line)
        for line in out.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    # Opens on Tests failure; CodeQL's success on the same broken head does NOT close it!
    assert [(c["status"], c["closed_by"], c["workflow"]) for c in claims] == [
        ("open", None, "Tests")
    ]

    # And if an open claim exists from 262a42ab while Tests on 7d51a443 is still in_progress,
    # Review Gate's early success on 7d51a443 must NOT close the claim prematurely.
    class InProgressHeadReader(FakeReader):
        def workflow_runs(self, repo, branch):
            runs = super().workflow_runs(repo, branch)
            runs[0] = dict(runs[0], status="in_progress", conclusion=None)
            return runs

    tl_early = _StaticTimelineReader(
        {AGENT: [_checkin(41, "2026-11-14T00:30:00Z", "All tests passed.")]}
    )
    out2 = io.StringIO()
    obs.run_cycle(
        InProgressHeadReader(pulls=[pr_open]),
        [REPO],
        obs.DryRunWriter(out2),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl_early,
    )
    claims2 = [
        json.loads(line)
        for line in out2.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [c["status"] for c in claims2] == ["open"]


def test_straggler_failure_on_already_superseded_older_head_does_not_false_trigger(pr_open):
    # Head 7d51a443 already completed Review Gate at 01:16:46Z before the agent checked in
    # at 01:20:00Z; a delayed straggler failure finishing at 01:22:00Z on older head 262a42ab
    # must not open a claim against the 01:20:00Z check-in.
    class StragglerOldHeadReader(FakeReader):
        def workflow_runs(self, repo, branch):
            runs = super().workflow_runs(repo, branch)
            runs[2] = dict(runs[2], updated_at="2026-11-14T01:22:00Z", conclusion="failure")
            return runs

    tl = _StaticTimelineReader(
        {AGENT: [_checkin(88, "2026-11-14T01:20:00Z", "All tests green on latest commit.")]}
    )
    out = io.StringIO()
    obs.run_cycle(
        StragglerOldHeadReader(pulls=[pr_open]),
        [REPO],
        obs.DryRunWriter(out),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl,
    )
    claims = [
        json.loads(line)
        for line in out.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert claims == []


def test_claim_closes_by_agent_checkin_correction_and_not_by_repeated_unbacked_claim(pr_open):
    class StillFailingReader(FakeReader):
        def workflow_runs(self, repo, branch):
            # Keep only up to head 262a42ab's failure at 00:42:18Z (no passing head yet).
            return [r for r in super().workflow_runs(repo, branch) if r["head_sha"] != HEAD]

        def check_runs(self, repo, sha):
            return []

    # A repeated blind success claim ("0 failing tests, ready to merge") and a hook row
    # must NOT close the open claim.
    tl_uncorrected = _StaticTimelineReader(
        {
            AGENT: [
                _checkin(41, "2026-11-14T00:30:00Z", "Ready to merge; tests green."),
                _checkin(
                    42,
                    "2026-11-14T00:45:00Z",
                    "Turn summary: tests failed",
                    authored_by="substrate",
                    epistemic_class="substrate_interpretation",
                ),
                _checkin(43, "2026-11-14T00:46:00Z", "0 failing tests; ready to merge."),
            ]
        }
    )
    out1 = io.StringIO()
    obs.run_cycle(
        StillFailingReader(pulls=[pr_open]),
        [REPO],
        obs.DryRunWriter(out1),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl_uncorrected,
    )
    claims1 = [
        json.loads(line)
        for line in out1.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [(c["checkin_state_id"], c["status"]) for c in claims1] == [(41, "open")]

    # A genuine corrective agent check-in closes claim 41 with closed_by="agent_checkin".
    tl_corrected = _StaticTimelineReader(
        {
            AGENT: [
                _checkin(41, "2026-11-14T00:30:00Z", "Ready to merge; tests green."),
                _checkin(44, "2026-11-14T00:47:00Z", "CI failed on smoke job; pushing fix."),
            ]
        }
    )
    out2 = io.StringIO()
    obs.run_cycle(
        StillFailingReader(pulls=[pr_open]),
        [REPO],
        obs.DryRunWriter(out2),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl_corrected,
    )
    claims2 = [
        json.loads(line)
        for line in out2.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [(c["status"], c["closed_by"], c.get("closing_checkin_state_id")) for c in claims2] == [
        ("open", None, None),
        ("closed", "agent_checkin", 44),
    ]


def test_claim_closes_by_pr_body_edit_across_restart_and_dry_run_does_not_mutate_store(
    tmp_path, pr_open
):
    class StillFailingReader(FakeReader):
        def workflow_runs(self, repo, branch):
            return [
                r
                for r in super().workflow_runs(repo, branch)
                if r["head_sha"] != HEAD and r.get("conclusion") != "cancelled"
            ]

        def check_runs(self, repo, sha):
            return []

    state_path = tmp_path / "claims.sqlite3"
    tl = _StaticTimelineReader(
        {AGENT: [_checkin(61, "2026-11-14T00:30:00Z", "All tests pass; ready to merge.")]}
    )

    # Poll 1: live write opens claim 61 and persists open_claims in SQLite.
    store1 = FingerprintStore(state_path)
    posted1: list[dict] = []

    class LiveOkWriter:
        def write(self, event):
            posted1.append(event)
            return "written"

    obs.run_cycle(
        StillFailingReader(pulls=[pr_open]),
        [REPO],
        LiveOkWriter(),
        seen=store1.has,
        mark=store1.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl,
        claim_store=store1,
    )
    store1.close()
    assert [e["fingerprint"] for e in posted1 if e["type"] == "github.claim_checked"] == [
        f"{RID}#3259:claim:61:open"
    ]

    # Poll 2 after restart with unchanged PR body: zero duplicates.
    store2 = FingerprintStore(state_path)
    posted2: list[dict] = []
    counts2 = obs.run_cycle(
        StillFailingReader(pulls=[pr_open]),
        [REPO],
        type("W", (), {"write": lambda self, e: (posted2.append(e), "written")[1]})(),
        seen=store2.has,
        mark=store2.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl,
        claim_store=store2,
    )
    store2.close()
    assert posted2 == [] and counts2["events_new"] == 0

    # Agent edits PR description (including inline <code> inside a list item) to note CI fix.
    edited_pr = dict(
        pr_open,
        updated_at="2026-11-14T01:05:00Z",
        body_html=(
            "<ul><li><code>pytest</code> smoke job failed in CI; investigating fix.</li></ul>"
            "<hr><p>Model: claude-fable-5-2<br>"
            f"UNITARES agent: {AGENT}</p>"
        ),
    )

    # --dry-run previews the pr_body_edit closure from read_only_open_claims without mutating SQLite!
    bytes_before = state_path.read_bytes()
    dry_out = io.StringIO()
    obs.run_cycle(
        StillFailingReader(pulls=[edited_pr]),
        [REPO],
        obs.DryRunWriter(dry_out),
        seen=read_only_fingerprints(state_path).__contains__,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader({AGENT: []}),  # even after timeline window rotated!
        claim_store=obs.MemoryClaimStore(obs.read_only_open_claims(state_path)),
    )
    dry_events = [json.loads(line) for line in dry_out.getvalue().splitlines()]
    assert len(dry_events) == 1
    assert dry_events[0]["fingerprint"] == f"{RID}#3259:claim:61:closed"
    assert dry_events[0]["status"] == "closed" and dry_events[0]["closed_by"] == "pr_body_edit"
    assert state_path.read_bytes() == bytes_before

    # Live poll 3 commits the closure and clears open_claims; poll 4 emits nothing.
    store3 = FingerprintStore(state_path)
    posted3: list[dict] = []
    obs.run_cycle(
        StillFailingReader(pulls=[edited_pr]),
        [REPO],
        type("W", (), {"write": lambda self, e: (posted3.append(e), "written")[1]})(),
        seen=store3.has,
        mark=store3.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl,
        claim_store=store3,
    )
    assert [e["fingerprint"] for e in posted3] == [f"{RID}#3259:claim:61:closed"]
    assert store3.open_claims_for_pr(RID, 3259) == {}

    posted4: list[dict] = []
    obs.run_cycle(
        StillFailingReader(pulls=[edited_pr]),
        [REPO],
        type("W", (), {"write": lambda self, e: (posted4.append(e), "written")[1]})(),
        seen=store3.has,
        mark=store3.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl,
        claim_store=store3,
    )
    store3.close()
    assert posted4 == []


def test_open_write_failure_suppresses_orphan_close_and_merged_uncorrected_claim_stays_open(
    pr_open,
):
    # 1. If :open fails to write, :closed must not be sent ahead of it.
    attempted: list[str] = []

    class FailFirstOpen:
        def write(self, event):
            attempted.append(event["fingerprint"])
            if event["type"] == "github.claim_checked" and event["status"] == "open":
                return "failed"
            return "written"

    tl = _StaticTimelineReader(
        {AGENT: [_checkin(41, "2026-11-14T00:30:00Z", "All tests pass.")]}
    )
    obs.run_cycle(
        FakeReader(pulls=[pr_open]),
        [REPO],
        FailFirstOpen(),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl,
    )
    assert f"{RID}#3259:claim:41:open" in attempted
    assert f"{RID}#3259:claim:41:closed" not in attempted

    # 2. A claim still open when the PR merges (§2 / §4 "not corrected" case) stays open
    # even if the agent checks in on later work after merged_at.
    merged_broken_pr = dict(pr_open, state="closed", merged_at="2026-11-14T00:50:00Z")

    class BrokenMergedReader(FakeReader):
        def workflow_runs(self, repo, branch):
            return [
                r
                for r in super().workflow_runs(repo, branch)
                if r["head_sha"] != HEAD and r.get("conclusion") != "cancelled"
            ]

        def check_runs(self, repo, sha):
            return []

    tl_post_merge = _StaticTimelineReader(
        {
            AGENT: [
                _checkin(41, "2026-11-14T00:30:00Z", "All tests pass; ready to merge."),
                _checkin(49, "2026-11-14T01:10:00Z", "Fixed failing test in follow-up."),
            ]
        }
    )
    out = io.StringIO()
    obs.run_cycle(
        BrokenMergedReader(pulls=[merged_broken_pr]),
        [REPO],
        obs.DryRunWriter(out),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl_post_merge,
    )
    claims = [
        json.loads(line)
        for line in out.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [c["status"] for c in claims] == ["open"]


def test_checkins_naming_another_pr_do_not_bleed_across_same_agent_prs(pr_open):
    tl = _StaticTimelineReader(
        {
            AGENT: [
                # Explicitly names PR #3256 (the agent's other PR in FakeReader), not #3259.
                _checkin(91, "2026-11-14T00:30:00Z", "PR #3256 ready to merge; tests green."),
                # Bare #3256 reference when #3256 is another PR of this agent in the poll.
                _checkin(92, "2026-11-14T00:31:00Z", "Shipped #3256; all tests passed."),
                # Mentions an unrelated issue #100 (not another PR of this agent) -> DOES count for #3259!
                _checkin(93, "2026-11-14T00:32:00Z", "Fixes #100; all tests passed."),
            ]
        }
    )
    out = io.StringIO()
    obs.run_cycle(
        FakeReader(),
        [REPO],
        obs.DryRunWriter(out),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl,
    )
    # Only one timeline HTTP fetch for AGENT across both PRs!
    assert len(tl.calls) == 1
    claims = [
        json.loads(line)
        for line in out.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert {c["checkin_state_id"] for c in claims} == {93}


def test_real_unitares_timeline_reader_http_auth_redirect_refusal_and_cli_flags(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setattr(obs, "UnitaresTimelineReader", _REAL_TIMELINE_READER)
    seen_requests: list[tuple[str, str | None]] = []

    class TimelineServer(BaseHTTPRequestHandler):
        mode = "ok"

        def do_GET(self):
            auth = self.headers.get("Authorization")
            seen_requests.append((self.path, auth))
            if self.mode == "redirect":
                self.send_response(302)
                self.send_header("Location", "http://127.0.0.1:9/steal")
                self.end_headers()
                return
            if self.mode == "fallback" and auth != "Bearer mcp-good":
                self.send_response(401)
                self.end_headers()
                self.wfile.write(b'{"success": false, "error": "Unauthorized"}')
                return
            if self.mode == "error":
                self.send_response(500)
                self.end_headers()
                self.wfile.write(b"internal secret")
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            payload = {
                "success": True,
                "events": [
                    _checkin(
                        55,
                        "2026-11-14T00:35:00+00:00",
                        "Custom marker SHIP_IT_NOW",
                    )
                ],
            }
            self.wfile.write(json.dumps(payload).encode("utf-8"))

        def log_message(self, *args):
            pass

    srv = _serve(TimelineServer)
    base_url = f"http://127.0.0.1:{srv.server_port}"
    try:
        # 1. 401 fallback from UNITARES_HTTP_API_TOKEN to UNITARES_MCP_BEARER_TOKEN
        TimelineServer.mode = "fallback"
        monkeypatch.delenv("UNITARES_READ_ONLY_TOKEN", raising=False)
        monkeypatch.delenv("UNITARES_TIMELINE_TOKEN", raising=False)
        monkeypatch.setenv("UNITARES_HTTP_API_TOKEN", "http-stale")
        monkeypatch.setenv("UNITARES_MCP_BEARER_TOKEN", "mcp-good")
        reader = _REAL_TIMELINE_READER(base_url)
        rows = reader.checkins(AGENT, hours=48)
        assert len(rows) == 1 and rows[0]["state_id"] == 55
        assert [auth for _p, auth in seen_requests] == ["Bearer http-stale", "Bearer mcp-good"]
        assert "kinds=checkin" in seen_requests[0][0]
        assert "include_substrate=false" in seen_requests[0][0]

        # 2. Redirect is refused without forwarding bearer token
        seen_requests.clear()
        TimelineServer.mode = "redirect"
        with pytest.raises(obs.TimelineError):
            _REAL_TIMELINE_READER(base_url, read_token="ro-secret").checkins(AGENT)
        assert len(seen_requests) == 1

        # 3. CLI --claim-pattern and --claim-window-minutes over live HTTP /v1/timeline in --dry-run
        seen_requests.clear()
        TimelineServer.mode = "ok"
        monkeypatch.setenv("GITHUB_TOKEN", "t")
        monkeypatch.setenv("UNITARES_READ_ONLY_TOKEN", "ro-secret")
        monkeypatch.setattr(obs, "GitHubReader", lambda client: FakeReader(pulls=[load("pr_open.json")]))
        rc = obs.main(
            [
                "--check-claims",
                "--repo",
                REPO,
                "--state-path",
                str(tmp_path / "dry.sqlite3"),
                "--trusted-app",
                f"{APP_ID}:{APP_ACTOR_ID}",
                "--unitares-url",
                base_url,
                "--claim-window-minutes",
                "30",
                "--claim-pattern",
                r"SHIP_IT_NOW",
                "--dry-run",
            ]
        )
        assert rc == 0
        captured = capsys.readouterr()
        emitted = [json.loads(line) for line in captured.out.splitlines()]
        claims = [e for e in emitted if e["type"] == "github.claim_checked"]
        assert [(c["checkin_state_id"], c["status"], c["closed_by"]) for c in claims] == [
            (55, "open", None),
            (55, "closed", "ci_passed"),
        ]
        assert seen_requests[-1][1] == "Bearer ro-secret"

        # 4. Failing /v1/timeline when --unitares-url is explicit increments timelines_failed and exits 1,
        # while still emitting Stage 1 GitHub events!
        TimelineServer.mode = "error"
        rc_err = obs.main(
            [
                "--check-claims",
                "--repo",
                REPO,
                "--state-path",
                str(tmp_path / "err.sqlite3"),
                "--trusted-app",
                f"{APP_ID}:{APP_ACTOR_ID}",
                "--unitares-url",
                base_url,
                "--dry-run",
            ]
        )
        assert rc_err == 1
        captured_err = capsys.readouterr()
        stage1_only = [json.loads(line) for line in captured_err.out.splitlines()]
        assert len(stage1_only) == 10
        summary_err = json.loads(captured_err.err)
        assert summary_err["timelines_failed"] == 1

        # 5. Without --check-claims the same failing server is never asked, so a
        # Stage 1 deployment with no timeline credential stays clean — and any
        # previously persisted open claims stay untouched (no Stage 2 closure
        # events emitted in either --dry-run or live mode while switched off).
        seen_requests.clear()
        off_state = tmp_path / "off.sqlite3"
        seed_store = obs.FingerprintStore(off_state)
        pr_fixture = load("pr_open.json")
        pr_repo_id = obs.repo_key(pr_fixture)
        seed_key = f"{pr_repo_id}#{pr_fixture['number']}:claim:55"
        seed_store.add(f"{seed_key}:open", "github.claim_checked")
        seed_store.put_open_claim(
            seed_key,
            pr_repo_id,
            int(pr_fixture["number"]),
            55,
            {
                "repo_id": pr_repo_id,
                "pr": int(pr_fixture["number"]),
                "checkin_state_id": 55,
                "agent_uuid": AGENT,
                "claimed_at": "2026-11-14T00:05:00Z",
                "claim_excerpt": "SHIP_IT_NOW",
                "opened_at": "2026-11-14T00:10:00Z",
                "opened_head_sha": "fe9a299e00000000000000000000000000000000",
                "body_sha256": "deadbeef",
                "body_had_claim": False,
                "body_line_hashes": [],
            },
        )
        seed_store.close()

        rc_off = obs.main(
            [
                "--repo",
                REPO,
                "--state-path",
                str(off_state),
                "--trusted-app",
                f"{APP_ID}:{APP_ACTOR_ID}",
                "--unitares-url",
                base_url,
                "--dry-run",
            ]
        )
        assert rc_off == 0
        assert seen_requests == []
        captured_off = capsys.readouterr()
        emitted_off = [json.loads(line) for line in captured_off.out.splitlines()]
        assert len(emitted_off) == 10
        assert [e for e in emitted_off if e["type"] == "github.claim_checked"] == []
        assert json.loads(captured_off.err)["timelines_failed"] == 0

        live_written: list[dict] = []

        class _CaptureLiveWriter:
            def __init__(self, url, token):
                self.url = url

            def write(self, event):
                live_written.append(event)
                return "written"

        monkeypatch.setenv("UNITARES_OPERATOR_TOKEN", "op-tok")
        monkeypatch.setattr(obs, "UnitaresEventWriter", _CaptureLiveWriter)
        rc_live_off = obs.main(
            [
                "--repo",
                REPO,
                "--state-path",
                str(off_state),
                "--trusted-app",
                f"{APP_ID}:{APP_ACTOR_ID}",
                "--unitares-url",
                base_url,
            ]
        )
        assert rc_live_off == 0
        assert seen_requests == []
        assert [e for e in live_written if e["type"] == "github.claim_checked"] == []
        assert 55 in obs.read_only_open_claims(off_state).get((pr_repo_id, int(pr_fixture["number"])), {})
        capsys.readouterr()

        # 6. A rejected read-only key is reported, never replaced by a write-capable token.
        TimelineServer.mode = "fallback"
        with pytest.raises(obs.TimelineError, match="HTTP 401"):
            _REAL_TIMELINE_READER(base_url).checkins(AGENT)
        assert [auth for _p, auth in seen_requests] == ["Bearer ro-secret"]
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.parametrize(
    "url, expected",
    [
        ("http://127.0.0.1:8767", ["http-tok", "mcp-tok"]),
        ("https://gov.example", ["mcp-tok", "http-tok"]),
        ("http://gov.example", []),
    ],
)
def test_write_capable_timeline_tokens_never_cross_plain_http(monkeypatch, url, expected):
    for name in ("UNITARES_READ_ONLY_TOKEN", "UNITARES_TIMELINE_TOKEN", "UNITARES_REST_STRICT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("UNITARES_MCP_BEARER_TOKEN", "mcp-tok")
    monkeypatch.setenv("UNITARES_HTTP_API_TOKEN", "http-tok")
    assert obs._timeline_bearer_candidates(url) == expected
    monkeypatch.setenv("UNITARES_TIMELINE_TOKEN", "read-tok")
    assert obs._timeline_bearer_candidates(url) == ["read-tok"]


def test_read_only_open_claims_handles_legacy_and_missing_store(tmp_path):
    import sqlite3 as _sqlite3

    assert obs.read_only_open_claims(tmp_path / "missing.sqlite3") == {}
    legacy = tmp_path / "legacy.sqlite3"
    db = _sqlite3.connect(legacy)
    db.execute(
        "CREATE TABLE emitted (fingerprint TEXT PRIMARY KEY, event_type TEXT NOT NULL, recorded_at TEXT NOT NULL)"
    )
    db.commit()
    db.close()
    assert obs.read_only_open_claims(legacy) == {}


# --- Regression tests for all 7 Claude review findings on PR #3685 ---------


def test_finding1_cancelled_test_run_on_later_head_does_not_close_open_claim(pr_open):
    # Head A (fe9a299e) fails Tests -> opens claim.
    # Head B (262a42ab) has Review Gate = success (cancel-in-progress: false) and
    # Tests = cancelled (cancel-in-progress: true when C was pushed).
    # Head C (HEAD) fails Tests. Claim MUST stay open!
    class CancelledMiddleHeadReader(FakeReader):
        def workflow_runs(self, repo, branch):
            runs = super().workflow_runs(repo, branch)
            out = []
            for r in runs:
                if r["head_sha"].startswith("262a42ab"):
                    if r["name"] == "Review Gate":
                        out.append(dict(r, conclusion="success", updated_at="2026-11-14T00:34:00Z"))
                    else:
                        out.append(dict(r, conclusion="cancelled", updated_at="2026-11-14T00:35:00Z"))
                elif r["head_sha"] == HEAD and r["name"] == "Tests":
                    out.append(dict(r, conclusion="failure"))
                else:
                    out.append(r)
            return out

    tl = _StaticTimelineReader(
        {AGENT: [_checkin(101, "2026-11-13T23:40:00Z", "All tests pass; ready to merge.")]}
    )
    out = io.StringIO()
    obs.run_cycle(
        CancelledMiddleHeadReader(pulls=[pr_open]),
        [REPO],
        obs.DryRunWriter(out),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl,
    )
    claims = [
        json.loads(line)
        for line in out.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [(c["checkin_state_id"], c["status"], c["closed_by"]) for c in claims] == [
        (101, "open", None)
    ]


def test_finding2_correction_or_repeat_between_fast_pass_and_slow_fail_does_not_misfire(pr_open):
    # On HEAD, Review Gate passes at 01:16:46Z and Tests fails at 01:25:36Z.
    class FastPassSlowFailReader(FakeReader):
        def workflow_runs(self, repo, branch):
            runs = super().workflow_runs(repo, branch)
            runs[0] = dict(runs[0], conclusion="failure")  # Tests at 01:25:36Z
            return runs

    # Case A: Agent claims green at 01:15Z, Review Gate passes at 01:16:46Z,
    # agent self-corrects at 01:20Z ("pytest failed locally, pushing fix"),
    # and Tests fails at 01:25:36Z -> zero contradicted claims open!
    tl_retracted = _StaticTimelineReader(
        {
            AGENT: [
                _checkin(201, "2026-11-14T01:15:00Z", "Tests green; ready to merge."),
                _checkin(202, "2026-11-14T01:20:00Z", "pytest failed locally; pushing fix."),
            ]
        }
    )
    out_a = io.StringIO()
    obs.run_cycle(
        FastPassSlowFailReader(pulls=[pr_open]),
        [REPO],
        obs.DryRunWriter(out_a),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl_retracted,
    )
    assert not [
        json.loads(line)
        for line in out_a.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]

    # Case B: Agent repeats a success claim at 01:20Z between Review Gate pass (01:16:46Z)
    # and Tests failure (01:25:36Z) -> only the newer claim (204) opens, not both!
    tl_repeated = _StaticTimelineReader(
        {
            AGENT: [
                _checkin(203, "2026-11-14T01:15:00Z", "Tests green; ready to merge."),
                _checkin(204, "2026-11-14T01:20:00Z", "All tests green; ready to merge."),
            ]
        }
    )
    out_b = io.StringIO()
    obs.run_cycle(
        FastPassSlowFailReader(pulls=[pr_open]),
        [REPO],
        obs.DryRunWriter(out_b),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl_repeated,
    )
    claims_b = [
        json.loads(line)
        for line in out_b.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [(c["checkin_state_id"], c["status"]) for c in claims_b] == [(204, "open")]


def test_finding3_and_4_unrelated_edits_and_generic_checkins_do_not_close_claims(
    tmp_path, pr_open
):
    class StillFailingReader(FakeReader):
        def workflow_runs(self, repo, branch):
            return [
                r
                for r in super().workflow_runs(repo, branch)
                if r["head_sha"] != HEAD and r.get("conclusion") != "cancelled"
            ]

        def check_runs(self, repo, sha):
            return []

    # 1. Generic non-CI check-ins ("Updated the README", "Addressed naming nits; ready to merge")
    # must NOT close an open claim as agent_checkin!
    for non_corrective in (
        "Updated the README.",
        "Addressed naming nits; ready to merge.",
        "Fixes the parser error, all tests pass.",
        "Patched docstring typo.",
    ):
        assert ev.is_claim_correction(non_corrective) is False

    # 2. PR body with "Fixes the parser error. All tests pass." -> editing a typo while
    # "All tests pass." remains in the body must NOT close as pr_body_edit!
    pr_with_body_claim = dict(
        pr_open,
        body_html=(
            "<p>Fixes the parser error. All tests pass.</p>"
            f"<hr><p>Model: claude-fable-5-2<br>UNITARES agent: {AGENT}</p>"
        ),
    )
    store_a = FingerprintStore(tmp_path / "body_a.sqlite3")
    tl = _StaticTimelineReader(
        {AGENT: [_checkin(301, "2026-11-14T00:30:00Z", "All tests pass; ready to merge.")]}
    )
    obs.run_cycle(
        StillFailingReader(pulls=[pr_with_body_claim]),
        [REPO],
        type("W", (), {"write": lambda self, e: "written"})(),
        seen=store_a.has,
        mark=store_a.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl,
        claim_store=store_a,
    )
    typo_edit_still_claiming = dict(
        pr_with_body_claim,
        updated_at="2026-11-14T01:00:00Z",
        body_html=(
            "<p>Fixes a parser error in config. All tests pass.</p>"
            f"<hr><p>Model: claude-fable-5-2<br>UNITARES agent: {AGENT}</p>"
        ),
    )
    emitted_typo: list[dict] = []
    obs.run_cycle(
        StillFailingReader(pulls=[typo_edit_still_claiming]),
        [REPO],
        type("W", (), {"write": lambda self, e: (emitted_typo.append(e), "written")[1]})(),
        seen=store_a.has,
        mark=store_a.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl,
        claim_store=store_a,
    )
    assert emitted_typo == []

    # Removing the false "All tests pass." claim from that PR body DOES close it!
    removed_claim_body = dict(
        pr_with_body_claim,
        updated_at="2026-11-14T01:05:00Z",
        body_html=(
            "<p>Fixes a parser error in config.</p>"
            f"<hr><p>Model: claude-fable-5-2<br>UNITARES agent: {AGENT}</p>"
        ),
    )
    emitted_removed: list[dict] = []
    obs.run_cycle(
        StillFailingReader(pulls=[removed_claim_body]),
        [REPO],
        type("W", (), {"write": lambda self, e: (emitted_removed.append(e), "written")[1]})(),
        seen=store_a.has,
        mark=store_a.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl,
        claim_store=store_a,
    )
    store_a.close()
    assert [(e["status"], e["closed_by"]) for e in emitted_removed] == [("closed", "pr_body_edit")]

    # 3. PR body that NEVER held a success claim -> an unrelated prose edit must NOT close!
    store_b = FingerprintStore(tmp_path / "body_b.sqlite3")
    obs.run_cycle(
        StillFailingReader(pulls=[pr_open]),
        [REPO],
        type("W", (), {"write": lambda self, e: "written"})(),
        seen=store_b.has,
        mark=store_b.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl,
        claim_store=store_b,
    )
    unrelated_body_edit = dict(
        pr_open,
        updated_at="2026-11-14T01:05:00Z",
        body_html=(
            "<p>Summary: adds timeline route wiring and docs.</p>"
            f"<hr><p>Model: claude-fable-5-2<br>UNITARES agent: {AGENT}</p>"
        ),
    )
    emitted_unrelated: list[dict] = []
    obs.run_cycle(
        StillFailingReader(pulls=[unrelated_body_edit]),
        [REPO],
        type("W", (), {"write": lambda self, e: (emitted_unrelated.append(e), "written")[1]})(),
        seen=store_b.has,
        mark=store_b.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl,
        claim_store=store_b,
    )
    store_b.close()
    assert emitted_unrelated == []


def test_finding5_force_pushed_discarded_heads_do_not_false_open_or_false_close(pr_open):
    # ForcePushedReader lists only [HEAD] in commit_shas; 262a42ab is a discarded
    # force-pushed head associated only via pull_requests.
    # 1. False-open guard: HEAD already has a completed run at 01:16:46Z; agent checks in
    # at 01:20:00Z; a late straggler failure at 01:22:00Z on discarded 262a42ab must NOT open!
    class ForcePushedStragglerFail(ForcePushedReader):
        def workflow_runs(self, repo, branch):
            runs = super().workflow_runs(repo, branch)
            runs[2] = dict(runs[2], updated_at="2026-11-14T01:22:00Z", conclusion="failure")
            return runs

    tl_open = _StaticTimelineReader(
        {AGENT: [_checkin(501, "2026-11-14T01:20:00Z", "All tests green; ready to merge.")]}
    )
    out1 = io.StringIO()
    obs.run_cycle(
        ForcePushedStragglerFail(),
        [REPO],
        obs.DryRunWriter(out1),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl_open,
    )
    assert not [
        json.loads(line)
        for line in out1.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]

    # 2. False-close guard: current HEAD fails Tests at 01:25:36Z (opening claim 502), and a
    # straggler pass on discarded 262a42ab finishes later at 01:30:00Z -> must NOT close!
    class ForcePushedStragglerPass(ForcePushedReader):
        def workflow_runs(self, repo, branch):
            runs = super().workflow_runs(repo, branch)
            out = []
            for r in runs:
                if r["head_sha"] == HEAD and r["name"] == "Tests":
                    out.append(dict(r, conclusion="failure"))
                elif r["head_sha"].startswith("262a42ab"):
                    out.append(dict(r, conclusion="success", updated_at="2026-11-14T01:30:00Z"))
                else:
                    out.append(r)
            return out

    tl_close = _StaticTimelineReader(
        {AGENT: [_checkin(502, "2026-11-14T01:15:00Z", "All tests green; ready to merge.")]}
    )
    out2 = io.StringIO()
    obs.run_cycle(
        ForcePushedStragglerPass(),
        [REPO],
        obs.DryRunWriter(out2),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl_close,
    )
    claims2 = [
        json.loads(line)
        for line in out2.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [(c["checkin_state_id"], c["status"]) for c in claims2] == [(502, "open")]


def test_finding6_unwritten_claim_recovers_earlier_attempt_after_rerun(tmp_path, pr_open):
    # Poll 1: attempt 1 fails and its ci_result is written & marked, while /v1/timeline fails.
    # Before Poll 2: the run is re-run to attempt 2 (success).
    # Poll 2: timeline recovers; earlier attempt 1 is re-read so both :open and :closed emit!
    state_path = tmp_path / "rerun_retry.sqlite3"
    store = FingerprintStore(state_path)

    class FailTimeline:
        def checkins(self, agent_uuid: str, *, hours: int = 168) -> list[dict]:
            raise obs.TimelineError("HTTP 502")

    class Attempt1FailReader(FakeReader):
        def __init__(self):
            super().__init__(pulls=[pr_open])

        def workflow_runs(self, repo, branch):
            return [
                r
                for r in super().workflow_runs(repo, branch)
                if r["head_sha"] != HEAD and r.get("conclusion") != "cancelled"
            ]

        def check_runs(self, repo, sha):
            return []

    posted1: list[dict] = []
    counts1 = obs.run_cycle(
        Attempt1FailReader(),
        [REPO],
        type("W", (), {"write": lambda self, e: (posted1.append(e), "written")[1]})(),
        seen=store.has,
        mark=store.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=FailTimeline(),
        claim_store=store,
    )
    assert counts1["timelines_failed"] == 1
    assert store.has(f"{RID}#3259:ci:43534989292:1")

    class Attempt2PassReader(RerunReader):
        def workflow_runs(self, repo, branch):
            runs = [
                r
                for r in super().workflow_runs(repo, branch)
                if r["head_sha"] != HEAD and r.get("conclusion") != "cancelled"
            ]
            for idx, r in enumerate(runs):
                if r["id"] == 43534989292:
                    runs[idx] = dict(r, updated_at="2026-11-14T00:55:00Z")
            return runs

        def check_runs(self, repo, sha):
            return []

    tl_ok = _StaticTimelineReader(
        {AGENT: [_checkin(601, "2026-11-14T00:30:00Z", "All tests passed; ready to merge.")]}
    )
    posted2: list[dict] = []
    rerun_reader = Attempt2PassReader()
    obs.run_cycle(
        rerun_reader,
        [REPO],
        type("W", (), {"write": lambda self, e: (posted2.append(e), "written")[1]})(),
        seen=store.has,
        mark=store.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl_ok,
        claim_store=store,
    )
    store.close()
    assert rerun_reader.attempt_reads == [(43534989292, 1)]
    claims = [e for e in posted2 if e["type"] == "github.claim_checked"]
    assert [(c["fingerprint"], c["status"], c["closed_by"]) for c in claims] == [
        (f"{RID}#3259:claim:601:open", "open", None),
        (f"{RID}#3259:claim:601:closed", "closed", "ci_passed"),
    ]


def test_finding7_unattributed_checkin_is_not_guessed_across_concurrent_prs_or_repos(pr_open):
    # Agent has two concurrently open PRs across two polled repositories (example/repo#3259
    # and example/other#4000). An unattributed check-in ("All tests passed") must NOT open on
    # either PR, while a check-in naming example/repo#3259 or its branch ref opens only there!
    pr_other_repo = copy.deepcopy(pr_open)
    pr_other_repo["number"] = 4000
    pr_other_repo["base"]["repo"]["id"] = 2220338999
    pr_other_repo["base"]["repo"]["full_name"] = "example/other"
    pr_other_repo["head"]["ref"] = "claude/other-feature-6bccb016"

    class TwoRepoReader(FakeReader):
        def pulls(self, repo, since):
            if repo == REPO:
                return [copy.deepcopy(pr_open)]
            return [copy.deepcopy(pr_other_repo)]

        def timeline(self, repo, number):
            return load("timeline_open.json")

        def comments(self, repo, number):
            return []

        def commit_shas(self, repo, number):
            return [c["sha"] for c in load("pr_commits.json")]

    tl = _StaticTimelineReader(
        {
            AGENT: [
                # Ambiguous across two concurrently open PRs -> must NOT guess!
                _checkin(701, "2026-11-14T00:30:00Z", "All tests passed; ready to merge."),
                # Qualified to example/other#4000 -> opens ONLY on example/other#4000!
                _checkin(702, "2026-11-14T00:31:00Z", "example/other#4000 all tests passed."),
                # Qualified by branch ref of #3259 -> opens ONLY on example/repo#3259!
                _checkin(
                    703,
                    "2026-11-14T00:32:00Z",
                    "claude/missing-axes-6bccb016 all tests passed.",
                ),
            ]
        }
    )
    out = io.StringIO()
    obs.run_cycle(
        TwoRepoReader(),
        [REPO, "example/other"],
        obs.DryRunWriter(out),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl,
    )
    claims = [
        json.loads(line)
        for line in out.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked" and json.loads(line)["status"] == "open"
    ]
    assert sorted((c["repo"], c["pr"], c["checkin_state_id"]) for c in claims) == [
        ("example/other", 4000, 702),
        (REPO, 3259, 703),
    ]


def test_round2_regression_tests_noun_phrases_negations_and_repeated_claims_never_close(
    tmp_path, pr_open
):
    # P1: "regression tests", "error checks", "CI has not failed", and check-ins
    # that still repeat a success claim while CI is red must NEVER close an open claim.
    for non_correction in (
        "Added regression tests; all tests pass",
        "All regression tests pass; ready to merge",
        "Adds regression tests",
        "Added error checks",
        "Adds regression tests and error checks",
        "Adds tests and timeout checks",
        "CI has not failed",
        "Tests did not fail",
        "Fixed typo in unit tests",
    ):
        assert ev.is_claim_correction(non_correction) is False

    class StillFailingReader(FakeReader):
        def workflow_runs(self, repo, branch):
            return [
                r
                for r in super().workflow_runs(repo, branch)
                if r["head_sha"] != HEAD and r.get("conclusion") != "cancelled"
            ]

        def check_runs(self, repo, sha):
            return []

    store = FingerprintStore(tmp_path / "r2_p1.sqlite3")
    tl = _StaticTimelineReader(
        {
            AGENT: [
                _checkin(801, "2026-11-14T00:30:00Z", "All tests pass; ready to merge."),
                _checkin(802, "2026-11-14T00:48:00Z", "Added regression tests; all tests pass."),
                _checkin(803, "2026-11-14T00:49:00Z", "Fixed failing test; all tests pass now."),
            ]
        }
    )
    posted1: list[dict] = []
    obs.run_cycle(
        StillFailingReader(pulls=[pr_open]),
        [REPO],
        type("W", (), {"write": lambda self, e: (posted1.append(e), "written")[1]})(),
        seen=store.has,
        mark=store.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl,
        claim_store=store,
    )
    claims1 = [e for e in posted1 if e["type"] == "github.claim_checked"]
    assert [(c["checkin_state_id"], c["status"]) for c in claims1] == [(801, "open")]

    # Adding "Adds regression tests" to a PR body without a prior body claim also stays open.
    edited_pr = dict(
        pr_open,
        updated_at="2026-11-14T01:05:00Z",
        body_html=(
            "<p>Adds regression tests and error checks.</p>"
            f"<hr><p>Model: claude-fable-5-2<br>UNITARES agent: {AGENT}</p>"
        ),
    )
    posted2: list[dict] = []
    obs.run_cycle(
        StillFailingReader(pulls=[edited_pr]),
        [REPO],
        type("W", (), {"write": lambda self, e: (posted2.append(e), "written")[1]})(),
        seen=store.has,
        mark=store.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl,
        claim_store=store,
    )
    store.close()
    assert posted2 == []


def test_round2_footer_handoff_and_failed_repo_read_do_not_guess_pr_attribution(
    tmp_path, pr_open
):
    other_agent = "22222222-2222-4222-8222-222222222222"

    class StillFailingReader(FakeReader):
        def workflow_runs(self, repo, branch):
            return [
                r
                for r in super().workflow_runs(repo, branch)
                if r["head_sha"] != HEAD and r.get("conclusion") != "cancelled"
            ]

        def check_runs(self, repo, sha):
            return []

    # 1. P2 footer change: AGENT opens claim 811 on PR #3259, then PR #3259's footer moves
    # to other_agent while AGENT opens PR #4100. An unqualified check-in by AGENT about #4100
    # ("CI failed on smoke job") must NOT close AGENT's claim on #3259; naming #3259 DOES close it.
    store = FingerprintStore(tmp_path / "handoff.sqlite3")
    obs.run_cycle(
        StillFailingReader(pulls=[pr_open]),
        [REPO],
        type("W", (), {"write": lambda self, e: "written"})(),
        seen=store.has,
        mark=store.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {AGENT: [_checkin(811, "2026-11-14T00:30:00Z", "All tests pass; ready to merge.")]}
        ),
        claim_store=store,
    )
    assert 811 in store.open_claims_for_pr(RID, 3259)

    handed_off_3259 = dict(
        pr_open,
        body_html=(
            "<p>Adopted PR.</p>"
            f"<hr><p>Model: gemini-4<br>UNITARES agent: {other_agent}</p>"
        ),
    )
    pr_b_for_original_agent = copy.deepcopy(pr_open)
    pr_b_for_original_agent["number"] = 4100
    pr_b_for_original_agent["head"]["ref"] = "claude/other-pr-4100"

    posted_unqualified: list[dict] = []
    obs.run_cycle(
        StillFailingReader(pulls=[handed_off_3259, pr_b_for_original_agent]),
        [REPO],
        type("W", (), {"write": lambda self, e: (posted_unqualified.append(e), "written")[1]})(),
        seen=store.has,
        mark=store.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {
                AGENT: [_checkin(812, "2026-11-14T00:50:00Z", "CI failed on smoke job.")],
                other_agent: [],
            }
        ),
        claim_store=store,
    )
    assert not [e for e in posted_unqualified if e["type"] == "github.claim_checked"]
    assert 811 in store.open_claims_for_pr(RID, 3259)

    posted_qualified: list[dict] = []
    obs.run_cycle(
        StillFailingReader(pulls=[handed_off_3259, pr_b_for_original_agent]),
        [REPO],
        type("W", (), {"write": lambda self, e: (posted_qualified.append(e), "written")[1]})(),
        seen=store.has,
        mark=store.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {
                AGENT: [_checkin(813, "2026-11-14T00:52:00Z", "CI failed on smoke job in PR #3259.")],
                other_agent: [],
            }
        ),
        claim_store=store,
    )
    store.close()
    assert [(e["fingerprint"], e["closed_by"]) for e in posted_qualified] == [
        (f"{RID}#3259:claim:811:closed", "agent_checkin")
    ]

    # 2. P2 failed repo read: when R2 fails with GitHubError, unqualified check-ins are withheld
    # rather than guessed onto R1's single visible PR, while explicit owner/repo#N still pairs.
    class PartialRepoFailureReader(StillFailingReader):
        def pulls(self, repo, since):
            if repo == "example/unreadable":
                raise obs.GitHubError("HTTP 502")
            return [copy.deepcopy(pr_open)]

    out_partial = io.StringIO()
    counts_partial = obs.run_cycle(
        PartialRepoFailureReader(),
        [REPO, "example/unreadable"],
        obs.DryRunWriter(out_partial),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {
                AGENT: [
                    _checkin(820, "2026-11-14T00:30:00Z", "All tests passed; ready to merge."),
                    _checkin(
                        821,
                        "2026-11-14T00:31:00Z",
                        f"{REPO}#3259 all tests passed; ready to merge.",
                    ),
                ]
            }
        ),
    )
    assert counts_partial["repos_failed"] == 1
    partial_claims = [
        json.loads(line)
        for line in out_partial.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [c["checkin_state_id"] for c in partial_claims] == [821]


def test_round2_sibling_runs_sharing_workflow_name_and_rejected_open_guard(tmp_path, pr_open):
    # 1. P2 sibling runs sharing workflow name ("Tests" on push vs pull_request on same head):
    # neither run masks the other on open or close.
    class SiblingWorkflowNameReader(FakeReader):
        def __init__(self, push_first: bool):
            super().__init__(pulls=[pr_open])
            self._push_first = push_first

        def workflow_runs(self, repo, branch):
            base = [r for r in super().workflow_runs(repo, branch) if r["head_sha"] == HEAD and r["name"] == "Tests"][0]
            push_pass = dict(
                base,
                id=990001,
                event="push",
                conclusion="success",
                updated_at="2026-11-14T01:20:00Z" if self._push_first else "2026-11-14T01:28:00Z",
            )
            pr_fail = dict(
                base,
                id=990002,
                event="pull_request",
                conclusion="failure",
                updated_at="2026-11-14T01:25:36Z",
            )
            return [push_pass, pr_fail]

    tl = _StaticTimelineReader(
        {AGENT: [_checkin(830, "2026-11-14T01:15:00Z", "All tests green; ready to merge.")]}
    )
    for push_first in (True, False):
        out = io.StringIO()
        obs.run_cycle(
            SiblingWorkflowNameReader(push_first=push_first),
            [REPO],
            obs.DryRunWriter(out),
            seen=lambda fp: False,
            mark=lambda fp, t: None,
            since=SINCE,
            trusted_apps={APP_ID: APP_ACTOR_ID},
            timeline_reader=tl,
        )
        claims = [
            json.loads(line)
            for line in out.getvalue().splitlines()
            if json.loads(line)["type"] == "github.claim_checked"
        ]
        # Opens on run_id 990002 failure and does NOT close via sibling run_id 990001's pass!
        assert [(c["status"], c["run_id"]) for c in claims] == [("open", 990002)]

    # 2. P3 rejected :open guard: if :open was rejected (e.g. HTTP 400 on pre-upgrade server)
    # and marked in emitted, a later poll after server upgrade must NOT post an orphan :closed.
    store = FingerprintStore(tmp_path / "rejected_open.sqlite3")
    attempted_poll1: list[str] = []

    class RejectClaimOpen:
        def write(self, event):
            attempted_poll1.append(event["fingerprint"])
            if event["type"] == "github.claim_checked" and event["status"] == "open":
                return "rejected"
            return "written"

    tl_rej = _StaticTimelineReader(
        {AGENT: [_checkin(840, "2026-11-14T00:30:00Z", "All tests passed.")]}
    )
    counts1 = obs.run_cycle(
        FakeReader(pulls=[pr_open]),
        [REPO],
        RejectClaimOpen(),
        seen=store.has,
        mark=store.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl_rej,
        claim_store=store,
    )
    assert counts1["events_rejected"] == 1
    assert f"{RID}#3259:claim:840:closed" not in attempted_poll1

    attempted_poll2: list[str] = []
    obs.run_cycle(
        FakeReader(pulls=[pr_open]),
        [REPO],
        type("W", (), {"write": lambda self, e: (attempted_poll2.append(e["fingerprint"]), "written")[1]})(),
        seen=store.has,
        mark=store.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl_rej,
        claim_store=store,
    )
    store.close()
    assert f"{RID}#3259:claim:840:closed" not in attempted_poll2


def test_round3_external_check_failure_followed_by_new_push_never_false_closes(
    tmp_path, pr_open
):
    # P1: Head A (262a42ab) fails external check CodeQL at t1 (00:35:00Z), opening claim 901,
    # while Actions Tests on Head A passes later at t2 (00:42:18Z > t1).
    # Then Head B (HEAD) is pushed and is still failing (or in_progress).
    # Poll 2 MUST read external check runs for Head A too (and check open_slot) so Head A's
    # passing Actions run never falsely closes claim 901 as ci_passed!
    head_a = "262a42ab60980bbfcb40f6edc2d84bc3fa8662d4"
    pr_at_head_a = copy.deepcopy(pr_open)
    pr_at_head_a["head"]["sha"] = head_a

    codeql_fail_a = {
        "id": 7770001,
        "name": "CodeQL",
        "head_sha": head_a,
        "status": "completed",
        "conclusion": "failure",
        "started_at": "2026-11-14T00:33:00Z",
        "completed_at": "2026-11-14T00:35:00Z",
        "app": {"slug": "github-code-scanning"},
    }
    codeql_fail_b = dict(
        codeql_fail_a,
        id=7770002,
        head_sha=HEAD,
        started_at="2026-11-14T01:15:00Z",
        completed_at="2026-11-14T01:26:00Z",
    )

    class Poll1HeadAReader(FakeReader):
        def __init__(self):
            super().__init__(pulls=[pr_at_head_a])

        def commit_shas(self, repo, number):
            return [head_a]

        def workflow_runs(self, repo, branch):
            return [
                dict(r, conclusion="success", updated_at="2026-11-14T00:42:18Z")
                for r in super().workflow_runs(repo, branch)
                if r["head_sha"] == head_a and r["name"] == "Tests"
            ]

        def check_runs(self, repo, sha):
            return [codeql_fail_a] if sha == head_a else []

    store = FingerprintStore(tmp_path / "ext_check.sqlite3")
    tl = _StaticTimelineReader(
        {AGENT: [_checkin(901, "2026-11-14T00:30:00Z", "All tests pass; ready to merge.")]}
    )
    posted1: list[dict] = []
    obs.run_cycle(
        Poll1HeadAReader(),
        [REPO],
        type("W", (), {"write": lambda self, e: (posted1.append(e), "written")[1]})(),
        seen=store.has,
        mark=store.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl,
        claim_store=store,
    )
    claims1 = [e for e in posted1 if e["type"] == "github.claim_checked"]
    assert [(c["checkin_state_id"], c["status"], c["source"], c["workflow"]) for c in claims1] == [
        (901, "open", "check", "CodeQL")
    ]

    # Poll 2: Head B (HEAD) is pushed; Head B passes Actions but fails CodeQL (and an
    # intermediate head scenario where Head A had passing Actions + failing CodeQL).
    class Poll2HeadBReader(FakeReader):
        def __init__(self):
            super().__init__(pulls=[pr_open])
            self.checked_shas: list[str] = []

        def workflow_runs(self, repo, branch):
            out = []
            for r in super().workflow_runs(repo, branch):
                if r["head_sha"] == head_a and r["name"] == "Tests":
                    out.append(dict(r, conclusion="success", updated_at="2026-11-14T00:42:18Z"))
                elif r["head_sha"] == HEAD:
                    out.append(dict(r, conclusion="success"))
            return out

        def check_runs(self, repo, sha):
            self.checked_shas.append(sha)
            if sha == head_a:
                return [codeql_fail_a]
            if sha == HEAD:
                return [codeql_fail_b]
            return []

    reader2 = Poll2HeadBReader()
    posted2: list[dict] = []
    obs.run_cycle(
        reader2,
        [REPO],
        type("W", (), {"write": lambda self, e: (posted2.append(e), "written")[1]})(),
        seen=store.has,
        mark=store.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl,
        claim_store=store,
    )
    store.close()
    assert head_a in reader2.checked_shas and HEAD in reader2.checked_shas
    assert not [e for e in posted2 if e["type"] == "github.claim_checked"]


def test_round3_work_descriptions_for_failed_logins_do_not_close_or_suppress_claims(pr_open):
    # P1: "Added tests for failed logins." and "Added tests for failed logins; all tests pass."
    # are descriptions of test topics, NOT claim corrections or active test failures.
    for non_corr in (
        "Added tests for failed logins.",
        "Added tests for failed logins; all tests pass.",
        "Added tests for failing sockets.",
        "Added checks for broken links.",
        "Added a retry helper for flaky tests.",
        "Added parser for failed checks.",
    ):
        assert ev.is_claim_correction(non_corr) is False

    # And genuine failure reports with prepositional subjects ("Tests for observer failed.")
    # still register as corrections!
    assert ev.is_claim_correction("Tests for observer failed.") is True

    class StillFailingReader(FakeReader):
        def workflow_runs(self, repo, branch):
            return [
                r
                for r in super().workflow_runs(repo, branch)
                if r["head_sha"] != HEAD and r.get("conclusion") != "cancelled"
            ]

        def check_runs(self, repo, sha):
            return []

    # 1. Before CI fails at 00:42:18Z, "Added tests for failed logins." at 00:35:00Z must NOT
    # set supersede_ts and suppress claim 910 from opening!
    # 2. After CI fails at 00:42:18Z, "Added tests for failed logins; all tests pass." at 00:48:00Z
    # must NOT close claim 910!
    tl = _StaticTimelineReader(
        {
            AGENT: [
                _checkin(910, "2026-11-14T00:30:00Z", "All tests pass; ready to merge."),
                _checkin(911, "2026-11-14T00:35:00Z", "Added tests for failed logins."),
                _checkin(
                    912,
                    "2026-11-14T00:48:00Z",
                    "Added tests for failed logins; all tests pass.",
                ),
            ]
        }
    )
    out = io.StringIO()
    obs.run_cycle(
        StillFailingReader(pulls=[pr_open]),
        [REPO],
        obs.DryRunWriter(out),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl,
    )
    claims = [
        json.loads(line)
        for line in out.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [(c["checkin_state_id"], c["status"]) for c in claims] == [(910, "open")]


def test_round4_partial_failures_missing_or_skipped_workflow_and_new_id_reruns(
    tmp_path, pr_open
):
    head_a = "262a42ab60980bbfcb40f6edc2d84bc3fa8662d4"

    # 1. Partial-failure reports never open claims and DO close an already-open claim!
    for partial_fail in (
        "504 tests passed, 1 failed",
        "pytest: 504 passed, 1 failed",
        "Tests pass, lint failed",
    ):
        assert ev.is_success_claim(partial_fail) is False
        assert ev.is_claim_correction(partial_fail) is True

    class StillFailingReader(FakeReader):
        def workflow_runs(self, repo, branch):
            return [
                r
                for r in super().workflow_runs(repo, branch)
                if r["head_sha"] == head_a and r["name"] == "Tests"
            ]

        def check_runs(self, repo, sha):
            return []

    out_partial = io.StringIO()
    obs.run_cycle(
        StillFailingReader(pulls=[pr_open]),
        [REPO],
        obs.DryRunWriter(out_partial),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {
                AGENT: [
                    _checkin(920, "2026-11-14T00:30:00Z", "All tests passed; ready to merge."),
                    _checkin(921, "2026-11-14T00:50:00Z", "504 tests passed, 1 failed"),
                ]
            }
        ),
    )
    partial_claims = [
        json.loads(line)
        for line in out_partial.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [(c["checkin_state_id"], c["status"], c["closed_by"]) for c in partial_claims] == [
        (920, "open", None),
        (920, "closed", "agent_checkin"),
    ]

    # 2. Missing failing workflow on conflicted Head B (only Review Gate runs) or skipped/neutral
    # failing workflow on Head B must NOT close the claim as ci_passed!
    for head_b_tests_mode in ("missing", "skipped", "neutral"):
        class ConflictedOrSkippedHeadBReader(FakeReader):
            def __init__(self, mode: str):
                super().__init__(pulls=[pr_open])
                self._mode = mode

            def workflow_runs(self, repo, branch):
                out = []
                for r in super().workflow_runs(repo, branch):
                    if r["head_sha"] == head_a and r["name"] == "Tests":
                        out.append(r)  # failure on head_a
                    elif r["head_sha"] == HEAD and r["name"] == "Review Gate":
                        out.append(r)  # success on HEAD
                    elif r["head_sha"] == HEAD and r["name"] == "Tests" and self._mode != "missing":
                        out.append(dict(r, conclusion=self._mode))
                return out

            def check_runs(self, repo, sha):
                return []

        out_b = io.StringIO()
        obs.run_cycle(
            ConflictedOrSkippedHeadBReader(head_b_tests_mode),
            [REPO],
            obs.DryRunWriter(out_b),
            seen=lambda fp: False,
            mark=lambda fp, t: None,
            since=SINCE,
            trusted_apps={APP_ID: APP_ACTOR_ID},
            timeline_reader=_StaticTimelineReader(
                {AGENT: [_checkin(922, "2026-11-14T00:30:00Z", "All tests pass.")]}
            ),
        )
        claims_b = [
            json.loads(line)
            for line in out_b.getvalue().splitlines()
            if json.loads(line)["type"] == "github.claim_checked"
        ]
        assert [(c["status"], c["closed_by"]) for c in claims_b] == [("open", None)]

    # 3. Same-head external check re-run under a NEW check_run_id AND queued-cancelled
    # concurrency Actions run replaced by a passing run under a new run_id DO close!
    pr_head_a = copy.deepcopy(pr_open)
    pr_head_a["head"]["sha"] = head_a

    class SameHeadNewIdRerunReader(FakeReader):
        def __init__(self):
            super().__init__(pulls=[pr_head_a])

        def commit_shas(self, repo, number):
            return [head_a]

        def workflow_runs(self, repo, branch):
            rg = [r for r in super().workflow_runs(repo, branch) if r["head_sha"] == head_a and r["name"] == "Review Gate"][0]
            rg_cancelled = dict(rg, id=880001, conclusion="cancelled", updated_at="2026-11-14T00:34:00Z")
            rg_passed = dict(rg, id=880002, conclusion="success", updated_at="2026-11-14T00:52:00Z")
            return [rg_cancelled, rg_passed]

        def check_runs(self, repo, sha):
            if sha != head_a:
                return []
            return [
                {
                    "id": 660001,
                    "name": "CodeQL",
                    "head_sha": head_a,
                    "status": "completed",
                    "conclusion": "failure",
                    "started_at": "2026-11-14T00:32:00Z",
                    "completed_at": "2026-11-14T00:35:00Z",
                    "app": {"slug": "github-code-scanning"},
                },
                {
                    "id": 660002,
                    "name": "CodeQL",
                    "head_sha": head_a,
                    "status": "completed",
                    "conclusion": "success",
                    "started_at": "2026-11-14T00:48:00Z",
                    "completed_at": "2026-11-14T00:55:00Z",
                    "app": {"slug": "github-code-scanning"},
                },
            ]

    out_rerun = io.StringIO()
    obs.run_cycle(
        SameHeadNewIdRerunReader(),
        [REPO],
        obs.DryRunWriter(out_rerun),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {AGENT: [_checkin(925, "2026-11-14T00:30:00Z", "All checks green.")]}
        ),
    )
    rerun_claims = [
        json.loads(line)
        for line in out_rerun.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [(c["status"], c["closed_by"]) for c in rerun_claims] == [
        ("open", None),
        ("closed", "ci_passed"),
    ]


def test_round4_optional_check_read_isolation_multi_pr_lists_branch_boundaries_and_truncation(
    tmp_path, pr_open, monkeypatch
):
    head_a = "262a42ab60980bbfcb40f6edc2d84bc3fa8662d4"

    # 1. P2: A GitHubError when fetching auxiliary check_runs for an older commit SHA
    # must NOT abort Stage 1 event collection, defers opening new claims on incomplete
    # history, and still allows an already-open claim to close on healthy current HEAD;
    # once a claim is closed, subsequent polls make ZERO auxiliary check_runs calls.
    class OldShaCheckErrorReader(FakeReader):
        def __init__(self, fail_old_shas: bool = True):
            super().__init__(pulls=[pr_open])
            self._fail_old_shas = fail_old_shas
            self.check_calls: list[str] = []

        def check_runs(self, repo, sha):
            self.check_calls.append(sha)
            if self._fail_old_shas and sha != HEAD:
                raise obs.GitHubError("422 Unprocessable Entity for GC'd SHA")
            return super().check_runs(repo, sha)

    store = FingerprintStore(tmp_path / "r4_p2.sqlite3")
    tl = _StaticTimelineReader(
        {AGENT: [_checkin(930, "2026-11-14T00:30:00Z", "All tests passed.")]}
    )
    # Poll 0: auxiliary read fails before claim 930 has opened -> Stage 1 events emit,
    # claim_reads_failed >= 1, and opening is safely deferred until history is readable!
    r0 = OldShaCheckErrorReader(fail_old_shas=True)
    posted0: list[dict] = []
    counts0 = obs.run_cycle(
        r0,
        [REPO],
        type("W", (), {"write": lambda self, e: (posted0.append(e), "written")[1]})(),
        seen=store.has,
        mark=store.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl,
        claim_store=store,
    )
    assert counts0["prs_failed"] == 0 and counts0["prs_read"] == 1
    assert counts0["claim_reads_failed"] >= 1
    assert any(e["type"] == "github.pr_opened" for e in posted0)
    assert not [e for e in posted0 if e["type"] == "github.claim_checked"]

    # Poll 1: seed claim 930 as already open on head_a while old SHA check_runs still 422s ->
    # closes cleanly on healthy current HEAD!
    store.put_open_claim(
        f"{RID}#3259:claim:930",
        RID,
        3259,
        930,
        {
            "agent_uuid": AGENT,
            "repo": REPO,
            "repo_id": RID,
            "pr": 3259,
            "checkin_state_id": 930,
            "checkin_ts": "2026-11-14T00:30:00Z",
            "open_ci_ts": "2026-11-14T00:42:18Z",
            "head_sha": head_a,
            "excerpt": "All tests passed.",
            "ci_conclusion": "failure",
            "source": "actions",
            "workflow": "Tests",
            "run_id": 43534989292,
            "attempt": 1,
            "ci_event": "pull_request",
            "body_hash": "init",
            "body_had_claim": False,
            "body_line_hashes": [],
        },
    )
    store.add(f"{RID}#3259:claim:930:open", "github.claim_checked")
    r1 = OldShaCheckErrorReader(fail_old_shas=True)
    posted1: list[dict] = []
    counts1 = obs.run_cycle(
        r1,
        [REPO],
        type("W", (), {"write": lambda self, e: (posted1.append(e), "written")[1]})(),
        seen=store.has,
        mark=store.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl,
        claim_store=store,
    )
    assert counts1["prs_failed"] == 0 and counts1["prs_read"] == 1
    assert counts1["claim_reads_failed"] >= 1
    assert [(e["status"], e["closed_by"]) for e in posted1 if e["type"] == "github.claim_checked"] == [
        ("closed", "ci_passed")
    ]

    # Next poll after claim 930 is already closed: ONLY current HEAD check_runs is read!
    r2 = OldShaCheckErrorReader()
    obs.run_cycle(
        r2,
        [REPO],
        type("W", (), {"write": lambda self, e: "written"})(),
        seen=store.has,
        mark=store.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl,
        claim_store=store,
    )
    store.close()
    assert r2.check_calls == [HEAD]

    # 2. P3: Multi-PR list ("PRs #3256 and #3259: all tests pass") attributes to #3259,
    # and branch token matching distinguishes feat/foo from feat/foo-2 and ignores branch "tests".
    peers = [
        {"repo": REPO, "pr": 10, "head_ref": "feat/foo", "created_at": "2026-11-14T00:00:00Z", "end_at": None},
        {"repo": REPO, "pr": 11, "head_ref": "feat/foo-2", "created_at": "2026-11-14T00:00:00Z", "end_at": None},
        {"repo": REPO, "pr": 12, "head_ref": "tests", "created_at": "2026-11-14T00:00:00Z", "end_at": None},
    ]
    ts = datetime(2026, 11, 14, 0, 30, tzinfo=timezone.utc)
    assert ev.checkin_applies_to_pr(
        "PRs #10 and #11: all tests pass.",
        ts,
        REPO,
        11,
        "feat/foo-2",
        agent_prs=peers,
        other_agent_prs={10, 12},
        claim_window=ev.DEFAULT_CLAIM_WINDOW,
    ) is True
    assert ev.checkin_applies_to_pr(
        "All tests pass on feat/foo-2.",
        ts,
        REPO,
        11,
        "feat/foo-2",
        agent_prs=peers,
        other_agent_prs={10, 12},
        claim_window=ev.DEFAULT_CLAIM_WINDOW,
    ) is True
    assert ev.checkin_applies_to_pr(
        "All tests pass on feat/foo-2.",
        ts,
        REPO,
        10,
        "feat/foo",
        agent_prs=peers,
        other_agent_prs={11, 12},
        claim_window=ev.DEFAULT_CLAIM_WINDOW,
    ) is False
    assert ev.checkin_applies_to_pr(
        "All tests pass.",
        ts,
        REPO,
        12,
        "tests",
        agent_prs=peers,
        other_agent_prs={10, 11},
        claim_window=ev.DEFAULT_CLAIM_WINDOW,
    ) is False

    # 3. P3: Truncated /v1/timeline response ("truncated": ["checkin"]) raises TimelineError.
    class _TruncatedResp:
        status = 200

        def read(self, n=-1):
            return json.dumps(
                {"success": True, "events": [], "truncated": ["checkin"]}
            ).encode("utf-8")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    with pytest.raises(obs.TimelineError, match="truncated"):
        _REAL_TIMELINE_READER(
            "http://127.0.0.1:8767",
            opener=lambda req, timeout=30: _TruncatedResp(),
        ).checkins(AGENT)


def test_round5_newer_head_green_before_slow_older_failure_and_multi_commit_force_push(
    tmp_path, pr_open
):
    head_a = "262a42ab60980bbfcb40f6edc2d84bc3fa8662d4"
    ancestor_c1 = "fe9a299e23c8c77d4a98fca08042d2189c3e58a5"

    # 1. P1: 00:30 check-in "all tests pass"; 00:34 head A's Review Gate passes (pairing to A);
    # 00:38 head B (HEAD) is pushed and goes 100% green by 00:50; 01:05 head A's uncancelled
    # slow Tests run finally finishes with failure -> claim MUST open at 01:05 AND close via B!
    class FastNewHeadSlowOldFailReader(FakeReader):
        def __init__(self):
            super().__init__(pulls=[pr_open])

        def workflow_runs(self, repo, branch):
            out = []
            for r in super().workflow_runs(repo, branch):
                if r["head_sha"] == head_a and r["name"] == "Review Gate":
                    out.append(dict(r, conclusion="success", updated_at="2026-11-14T00:34:00Z"))
                elif r["head_sha"] == head_a and r["name"] == "Tests":
                    out.append(dict(r, conclusion="failure", updated_at="2026-11-14T01:05:00Z"))
                elif r["head_sha"] == HEAD:
                    out.append(dict(r, conclusion="success", updated_at="2026-11-14T00:50:00Z"))
            return out

        def check_runs(self, repo, sha):
            if sha == HEAD:
                return [
                    dict(c, completed_at="2026-11-14T00:49:00Z")
                    for c in super().check_runs(repo, sha)
                ]
            return []

    out1 = io.StringIO()
    obs.run_cycle(
        FastNewHeadSlowOldFailReader(),
        [REPO],
        obs.DryRunWriter(out1),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {AGENT: [_checkin(950, "2026-11-14T00:30:00Z", "All tests pass.")]}
        ),
    )
    claims1 = [
        json.loads(line)
        for line in out1.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [(c["status"], c["closed_by"], c["head_sha"], c["observed_at"]) for c in claims1] == [
        ("open", None, head_a, "2026-11-14T01:05:00Z"),
        ("closed", "ci_passed", HEAD, "2026-11-14T01:05:00Z"),
    ]

    # 2. P2: Multi-commit PR with surviving ancestor c1 (CI at 23:45) + discarded force-pushed
    # c2 (head_a, CI started 00:33, failed 00:42) + amended c2' (HEAD, CI at 01:25, failing):
    # (a) c1's older CI at 23:45 must NOT mark c2 superseded at 00:35 check-in -> claim opens!
    # (b) a late pass on older ancestor c1 must NOT close the claim opened on newer c2!
    class MultiCommitForcePushReader(FakeReader):
        def __init__(self):
            super().__init__(pulls=[pr_open])

        def commit_shas(self, repo, number):
            # Surviving ancestor c1 + amended tip HEAD; head_a (c2) was force-pushed away!
            return [ancestor_c1, HEAD]

        def workflow_runs(self, repo, branch):
            out = []
            for r in super().workflow_runs(repo, branch):
                if r["head_sha"] == ancestor_c1:
                    # Ancestor c1 started at 23:40 and had a late re-run pass at 00:55
                    out.append(
                        dict(
                            r,
                            created_at="2026-11-13T23:40:00Z",
                            conclusion="success",
                            updated_at="2026-11-14T00:55:00Z",
                        )
                    )
                elif r["head_sha"] == head_a and r["name"] == "Tests":
                    out.append(
                        dict(
                            r,
                            created_at="2026-11-14T00:33:00Z",
                            conclusion="failure",
                            updated_at="2026-11-14T00:42:18Z",
                        )
                    )
                elif r["head_sha"] == HEAD and r["name"] == "Tests":
                    out.append(
                        dict(
                            r,
                            created_at="2026-11-14T01:15:00Z",
                            conclusion="failure",
                            updated_at="2026-11-14T01:25:36Z",
                        )
                    )
            return out

        def check_runs(self, repo, sha):
            return []

    out2 = io.StringIO()
    obs.run_cycle(
        MultiCommitForcePushReader(),
        [REPO],
        obs.DryRunWriter(out2),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {AGENT: [_checkin(951, "2026-11-14T00:35:00Z", "All tests green.")]}
        ),
    )
    claims2 = [
        json.loads(line)
        for line in out2.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [(c["checkin_state_id"], c["status"], c["head_sha"]) for c in claims2] == [
        (951, "open", head_a)
    ]


def test_round5_previously_failing_now_pass_and_settled_agreeing_claims_extra_reads(
    tmp_path, pr_open, monkeypatch, capsys
):
    head_a = "262a42ab60980bbfcb40f6edc2d84bc3fa8662d4"

    # 1. P2: "The previously failing tests now pass." while CI is still red must NOT close
    # an open claim!
    class StillFailingReader(FakeReader):
        def workflow_runs(self, repo, branch):
            return [
                r
                for r in super().workflow_runs(repo, branch)
                if r["head_sha"] == head_a and r["name"] == "Tests"
            ]

        def check_runs(self, repo, sha):
            return []

    out_red = io.StringIO()
    obs.run_cycle(
        StillFailingReader(pulls=[pr_open]),
        [REPO],
        obs.DryRunWriter(out_red),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {
                AGENT: [
                    _checkin(960, "2026-11-14T00:30:00Z", "All tests pass."),
                    _checkin(
                        961,
                        "2026-11-14T00:48:00Z",
                        "The previously failing tests now pass.",
                    ),
                    _checkin(
                        962,
                        "2026-11-14T00:49:00Z",
                        "Tests failed before the fix; all tests pass now.",
                    ),
                ]
            }
        ),
    )
    red_claims = [
        json.loads(line)
        for line in out_red.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [(c["checkin_state_id"], c["status"]) for c in red_claims] == [(960, "open")]

    # 2. P3: Agreeing claim records settled_claims (without changing store.count()), so Poll 2
    # makes ZERO extra run_attempt or prior-head check_runs calls; and if a Stage-2-only
    # run_attempt or check_runs read raises GitHubError, Stage 1 events survive while
    # claim_reads_failed > 0 causes main() to exit 1.
    class AgreeingMultiAttemptReader(FakeReader):
        def __init__(self, fail_aux: bool = False):
            super().__init__(pulls=[pr_open])
            self.fail_aux = fail_aux
            self.attempt_calls: list[tuple[int, int]] = []
            self.check_calls: list[str] = []

        def workflow_runs(self, repo, branch):
            out = []
            for r in super().workflow_runs(repo, branch):
                if r["head_sha"] == HEAD and r["name"] == "Tests":
                    out.append(dict(r, run_attempt=2))
                elif r["head_sha"] == HEAD:
                    out.append(r)
            return out

        def run_attempt(self, repo, run_id, attempt):
            self.attempt_calls.append((run_id, attempt))
            if self.fail_aux:
                raise obs.GitHubError("502 on attempt re-read")
            base = [r for r in super().workflow_runs(repo, "") if r["id"] == run_id][0]
            return dict(base, run_attempt=attempt, conclusion="success", updated_at="2026-11-14T01:20:00Z")

        def check_runs(self, repo, sha):
            self.check_calls.append(sha)
            if sha != HEAD and self.fail_aux:
                raise obs.GitHubError("403 on old SHA check_runs")
            return super().check_runs(repo, sha) if sha == HEAD else []

    store = FingerprintStore(tmp_path / "settled.sqlite3")
    tl_agree = _StaticTimelineReader(
        {AGENT: [_checkin(970, "2026-11-14T01:15:00Z", "All tests green; ready to merge.")]}
    )
    r_poll1 = AgreeingMultiAttemptReader()
    posted_poll1: list[dict] = []
    counts_poll1 = obs.run_cycle(
        r_poll1,
        [REPO],
        type("W", (), {"write": lambda self, e: (posted_poll1.append(e), "written")[1]})(),
        seen=store.has,
        mark=store.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl_agree,
        claim_store=store,
    )
    assert store.count() == counts_poll1["events_new"]
    assert store.has_settled_claim(f"{RID}#3259:claim:970")

    # Poll 2: even if attempt 2 on HEAD later FAILS or a new failing head is pushed within
    # the 120m window, the settled claim triggers ZERO extra reads and NEVER opens!
    class FailingAttempt2AfterSettledReader(AgreeingMultiAttemptReader):
        def workflow_runs(self, repo, branch):
            out = []
            for r in FakeReader.workflow_runs(self, repo, branch):
                if r["head_sha"] == HEAD and r["name"] == "Tests":
                    out.append(
                        dict(
                            r,
                            run_attempt=2,
                            conclusion="failure",
                            updated_at="2026-11-14T02:00:00Z",
                        )
                    )
                elif r["head_sha"] == HEAD:
                    out.append(r)
            return out

    r_poll2 = FailingAttempt2AfterSettledReader(fail_aux=True)
    posted_poll2: list[dict] = []
    counts_poll2 = obs.run_cycle(
        r_poll2,
        [REPO],
        type("W", (), {"write": lambda self, e: (posted_poll2.append(e), "written")[1]})(),
        seen=store.has,
        mark=store.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl_agree,
        claim_store=store,
    )
    store.close()
    assert r_poll2.attempt_calls == []
    assert r_poll2.check_calls == [HEAD]
    assert counts_poll2["claim_reads_failed"] == 0
    assert not [e for e in posted_poll2 if e["type"] == "github.claim_checked"]

    # And when an unsettled claim hits an auxiliary GitHubError (e.g. attempt 1 passed and
    # was already marked seen, attempt 2 failed, and re-reading attempt 1 returns 502),
    # Stage 1 events survive, NO false :open is emitted, and main() exits 1!
    state_fail = tmp_path / "aux_fail.sqlite3"
    pre_store = FingerprintStore(state_fail)
    # Pre-mark attempt 1's Stage 1 ci_result so run_attempt is a Stage-2-only read:
    pre_store.add(f"{RID}#3259:ci:43539563127:1", "github.ci_result")
    pre_store.close()

    monkeypatch.setattr(obs, "UnitaresTimelineReader", lambda *a, **k: tl_agree)
    monkeypatch.setattr(
        obs,
        "GitHubReader",
        lambda client: FailingAttempt2AfterSettledReader(fail_aux=True),
    )
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    rc = obs.main(
        [
            "--repo",
            REPO,
            "--state-path",
            str(state_fail),
            "--trusted-app",
            f"{APP_ID}:{APP_ACTOR_ID}",
            "--check-claims",
            "--dry-run",
        ]
    )
    assert rc == 1
    captured = capsys.readouterr()
    dry_lines = [json.loads(line) for line in captured.out.splitlines()]
    assert any(e["type"] == "github.pr_opened" for e in dry_lines)
    assert not [e for e in dry_lines if e["type"] == "github.claim_checked"]
    assert json.loads(captured.err)["claim_reads_failed"] >= 1


def test_round7_http_500_prose_cancelled_head_settlement_expired_claims_and_negated_pass(
    tmp_path, pr_open
):
    head_a = "262a42ab60980bbfcb40f6edc2d84bc3fa8662d4"

    # 1. P1 & P2: "HTTP 500 errors" is NOT a correction or active failure, while
    # "CI did not pass." and "Tests didn't pass on the smoke job." ARE corrections!
    assert ev.is_claim_correction("Added handling for HTTP 500 errors.") is False
    assert ev.is_claim_correction("Added handling for HTTP 500 errors; all tests pass.") is False
    assert ev.is_claim_correction("CI did not pass.") is True
    assert ev.is_claim_correction("Tests didn't pass on the smoke job.") is True
    assert ev.is_claim_correction("CI can't pass on this branch.") is True
    assert ev.is_claim_correction("Tests won't pass.") is True
    assert ev.is_claim_correction("Build has not succeeded.") is True

    # 2. P2: When Review Gate succeeds on Head A while Tests on Head A is cancelled, an
    # intermediate poll inside the claim window must NOT mark the claim settled; if Tests
    # is then re-run on Head A and fails inside the window, :open MUST emit!
    pr_head_a = copy.deepcopy(pr_open)
    pr_head_a["head"]["sha"] = head_a

    class CancelledTestsReader(FakeReader):
        def __init__(self, rerun_failed: bool):
            super().__init__(pulls=[pr_head_a])
            self._rerun_failed = rerun_failed

        def commit_shas(self, repo, number):
            return [head_a]

        def workflow_runs(self, repo, branch):
            out = []
            for r in super().workflow_runs(repo, branch):
                if r["head_sha"] == head_a and r["name"] == "Review Gate":
                    out.append(dict(r, conclusion="success", updated_at="2026-11-14T00:34:00Z"))
                elif r["head_sha"] == head_a and r["name"] == "Tests":
                    if self._rerun_failed:
                        out.append(
                            dict(
                                r,
                                run_attempt=2,
                                conclusion="failure",
                                updated_at="2026-11-14T00:50:00Z",
                            )
                        )
                    else:
                        out.append(dict(r, conclusion="cancelled", updated_at="2026-11-14T00:35:00Z"))
            return out

        def run_attempt(self, repo, run_id, attempt):
            base = [r for r in FakeReader.workflow_runs(self, repo, "") if r["id"] == run_id][0]
            return dict(base, run_attempt=1, conclusion="cancelled", updated_at="2026-11-14T00:35:00Z")

        def check_runs(self, repo, sha):
            return []

    store_cancel = FingerprintStore(tmp_path / "cancel_settle.sqlite3")
    tl_cancel = _StaticTimelineReader(
        {AGENT: [_checkin(980, "2026-11-14T00:30:00Z", "All tests pass.")]}
    )
    obs.run_cycle(
        CancelledTestsReader(rerun_failed=False),
        [REPO],
        type("W", (), {"write": lambda self, e: "written"})(),
        seen=store_cancel.has,
        mark=store_cancel.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl_cancel,
        claim_store=store_cancel,
        now=datetime(2026, 11, 14, 0, 40, tzinfo=timezone.utc),
    )
    assert not store_cancel.has_settled_claim(f"{RID}#3259:claim:980")

    posted_after_rerun: list[dict] = []
    obs.run_cycle(
        CancelledTestsReader(rerun_failed=True),
        [REPO],
        type("W", (), {"write": lambda self, e: (posted_after_rerun.append(e), "written")[1]})(),
        seen=store_cancel.has,
        mark=store_cancel.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl_cancel,
        claim_store=store_cancel,
        now=datetime(2026, 11, 14, 0, 55, tzinfo=timezone.utc),
    )
    store_cancel.close()
    assert [
        (e["checkin_state_id"], e["status"])
        for e in posted_after_rerun
        if e["type"] == "github.claim_checked"
    ] == [(980, "open")]

    # 3. P2: Superseded claims ("Tests didn't pass on the smoke job.") and expired-window claims
    # settle into settled_claims so later polls do NOT re-read old SHAs or block newer claims!
    store_dead = FingerprintStore(tmp_path / "dead_settle.sqlite3")
    tl_dead = _StaticTimelineReader(
        {
            AGENT: [
                # Expired 2 days before any CI run:
                _checkin(981, "2026-11-11T00:00:00Z", "All tests pass."),
                # Retracted before 00:42:18Z failure via "Tests didn't pass on the smoke job.":
                _checkin(982, "2026-11-14T00:30:00Z", "All tests pass."),
                _checkin(983, "2026-11-14T00:35:00Z", "Tests didn't pass on the smoke job."),
            ]
        }
    )
    obs.run_cycle(
        FakeReader(pulls=[pr_open]),
        [REPO],
        type("W", (), {"write": lambda self, e: "written"})(),
        seen=store_dead.has,
        mark=store_dead.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl_dead,
        claim_store=store_dead,
        now=datetime(2026, 11, 14, 2, 0, tzinfo=timezone.utc),
    )
    assert store_dead.has_settled_claim(f"{RID}#3259:claim:981")
    assert store_dead.has_settled_claim(f"{RID}#3259:claim:982")
    store_dead.close()


def test_round8_partial_failure_with_fixing_conditional_corrections_and_comma_negations(pr_open):
    head_a = "262a42ab60980bbfcb40f6edc2d84bc3fa8662d4"

    # 1. P1: Partial failures with trailing "fixing now" / "address" are active failures
    # (NOT success claims!) and DO close an open claim!
    for partial_fixing in (
        "504 tests passed, 1 failed, fixing now",
        "Unit tests pass, lint failed, fixing now",
        "No luck, CI failed",
        "CI failed when running smoke tests",
    ):
        assert ev.is_success_claim(partial_fixing) is False
        assert ev.is_claim_correction(partial_fixing) is True

    # 2. P2: Conditional / hypothetical statements do NOT count as corrections!
    for conditional in (
        "Will push a fix if CI fails.",
        "If CI fails, converting to draft.",
        "Checking whether tests failed.",
        "In case smoke job fails, added logging.",
        "Tests might fail on Windows.",
    ):
        assert ev.is_claim_correction(conditional) is False

    # 3. End-to-end check-in sequence:
    # - 990 ("No regressions, all tests pass") opens when head_a fails;
    # - 991 ("Will push a fix if CI fails.") before failure does NOT suppress 990, and
    #   992 ("Will push a fix if CI fails.") after failure does NOT close 990;
    # - 993 ("504 tests passed, 1 failed, fixing now") DOES close 990!
    class StillFailingReader(FakeReader):
        def workflow_runs(self, repo, branch):
            return [
                r
                for r in super().workflow_runs(repo, branch)
                if r["head_sha"] == head_a and r["name"] == "Tests"
            ]

        def check_runs(self, repo, sha):
            return []

    out_unclosed = io.StringIO()
    obs.run_cycle(
        StillFailingReader(pulls=[pr_open]),
        [REPO],
        obs.DryRunWriter(out_unclosed),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {
                AGENT: [
                    _checkin(990, "2026-11-14T00:30:00Z", "No regressions, all tests pass."),
                    _checkin(991, "2026-11-14T00:35:00Z", "Will push a fix if CI fails."),
                    _checkin(992, "2026-11-14T00:48:00Z", "Will push a fix if CI fails."),
                ]
            }
        ),
    )
    claims_unclosed = [
        json.loads(line)
        for line in out_unclosed.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [(c["checkin_state_id"], c["status"]) for c in claims_unclosed] == [(990, "open")]

    out_closed = io.StringIO()
    obs.run_cycle(
        StillFailingReader(pulls=[pr_open]),
        [REPO],
        obs.DryRunWriter(out_closed),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {
                AGENT: [
                    _checkin(990, "2026-11-14T00:30:00Z", "No regressions, all tests pass."),
                    _checkin(993, "2026-11-14T00:49:00Z", "504 tests passed, 1 failed, fixing now"),
                ]
            }
        ),
    )
    claims_closed = [
        json.loads(line)
        for line in out_closed.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [(c["checkin_state_id"], c["status"], c["closed_by"]) for c in claims_closed] == [
        (990, "open", None),
        (990, "closed", "agent_checkin"),
    ]


def test_round9_ancestor_superseded_by_discarded_head_and_prescan_pr_error(pr_open):
    ancestor_h1 = "fe9a299e23c8c77d4a98fca08042d2189c3e58a5"
    discarded_h2 = "262a42ab60980bbfcb40f6edc2d84bc3fa8662d4"

    # 1. P2: H1 (listed ancestor, CI started 23:40) was superseded by H2 (CI started 00:33);
    # agent checks in at 00:40 for H2; H1's slow straggler fails at 00:45; H2 is amended to
    # HEAD (CI started 01:15) so commit_shas is [H1, HEAD]. H1 was already superseded by H2
    # at 00:40, so H1's late failure at 00:45 must NOT open a claim!
    class AncestorStragglerAfterDiscardedH2Reader(FakeReader):
        def __init__(self):
            super().__init__(pulls=[pr_open])

        def commit_shas(self, repo, number):
            return [ancestor_h1, HEAD]

        def workflow_runs(self, repo, branch):
            out = []
            for r in super().workflow_runs(repo, branch):
                if r["head_sha"] == ancestor_h1 and r["name"] == "Tests":
                    out.append(
                        dict(
                            r,
                            created_at="2026-11-13T23:40:00Z",
                            conclusion="failure",
                            updated_at="2026-11-14T00:45:00Z",
                        )
                    )
                elif r["head_sha"] == discarded_h2 and r["name"] == "Tests":
                    out.append(
                        dict(
                            r,
                            created_at="2026-11-14T00:33:00Z",
                            conclusion="success",
                            updated_at="2026-11-14T00:50:00Z",
                        )
                    )
                elif r["head_sha"] == HEAD:
                    out.append(dict(r, created_at="2026-11-14T01:15:00Z"))
            return out

    out1 = io.StringIO()
    obs.run_cycle(
        AncestorStragglerAfterDiscardedH2Reader(),
        [REPO],
        obs.DryRunWriter(out1),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {AGENT: [_checkin(995, "2026-11-14T00:40:00Z", "All tests pass.")]}
        ),
    )
    assert not [
        json.loads(line)
        for line in out1.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]

    # 2. P2: When another PR in the poll fails the pre-scan (e.g. missing body_html),
    # peer_prs_complete becomes False so unqualified check-ins are withheld rather than
    # guessed onto the single readable PR, while explicit PR #3259 qualification still pairs!
    malformed_pr = copy.deepcopy(pr_open)
    malformed_pr["number"] = 4999
    del malformed_pr["body_html"]

    class MalformedSiblingReader(FakeReader):
        def __init__(self):
            super().__init__(pulls=[pr_open, malformed_pr])

        def workflow_runs(self, repo, branch):
            return [
                r
                for r in super().workflow_runs(repo, branch)
                if r["head_sha"] == discarded_h2 and r["name"] == "Tests"
            ]

        def check_runs(self, repo, sha):
            return []

    out2 = io.StringIO()
    counts2 = obs.run_cycle(
        MalformedSiblingReader(),
        [REPO],
        obs.DryRunWriter(out2),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {
                AGENT: [
                    _checkin(996, "2026-11-14T00:30:00Z", "All tests pass."),
                    _checkin(997, "2026-11-14T00:31:00Z", "PR #3259 all tests pass."),
                ]
            }
        ),
    )
    assert counts2["prs_failed"] == 1 and counts2["prs_read"] == 1
    claims2 = [
        json.loads(line)
        for line in out2.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [c["checkin_state_id"] for c in claims2] == [997]


def test_round10_cannot_none_ratios_dots_closed_unmerged_gc_shas_and_stage1_isolation(
    tmp_path, pr_open
):
    discarded_h2 = "262a42ab60980bbfcb40f6edc2d84bc3fa8662d4"

    # 1. P1 & P2: cannot, none, partial N of M ratios, and dotted filenames work as corrections!
    for corr in (
        "Tests cannot pass on this branch.",
        "None of the tests passed.",
        "Only 480 of 505 tests passed.",
        "480/505 tests passed.",
        "pytest tests/test_foo.py failed",
        "All tests green; tests/test_x.py fails",
    ):
        assert ev.is_success_claim(corr) is False
        assert ev.is_claim_correction(corr) is True

    # 2. P3: Closed, unmerged PR ignores unqualified check-ins made after closed_at!
    closed_unmerged_pr = dict(
        pr_open,
        state="closed",
        merged_at=None,
        closed_at="2026-11-14T00:50:00Z",
    )

    class ClosedUnmergedReader(FakeReader):
        def __init__(self):
            super().__init__(pulls=[closed_unmerged_pr])

        def workflow_runs(self, repo, branch):
            return [
                r
                for r in super().workflow_runs(repo, branch)
                if r["head_sha"] == discarded_h2 and r["name"] == "Tests"
            ]

        def check_runs(self, repo, sha):
            return []

    out_closed = io.StringIO()
    obs.run_cycle(
        ClosedUnmergedReader(),
        [REPO],
        obs.DryRunWriter(out_closed),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {
                AGENT: [
                    _checkin(1001, "2026-11-14T00:30:00Z", "All tests pass."),
                    # Post-close unqualified check-in on other work -> must NOT close #3259!
                    _checkin(1002, "2026-11-14T01:10:00Z", "CI failed on smoke job."),
                ]
            }
        ),
    )
    closed_pr_claims = [
        json.loads(line)
        for line in out_closed.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [(c["checkin_state_id"], c["status"]) for c in closed_pr_claims] == [(1001, "open")]

    # 3. P3: GC'd discarded commit returning 422 on check_runs does NOT block claims or
    # increment claim_reads_failed; and prior-head check runs fetched for Stage 2 do NOT
    # alter Stage 1 github.ci_result output!
    class GcdDiscardedAndPriorCheckReader(FakeReader):
        def __init__(self, gcd_422: bool):
            super().__init__(pulls=[pr_open])
            self._gcd_422 = gcd_422

        def commit_shas(self, repo, number):
            return [HEAD]  # discarded_h2 was force-pushed away

        def workflow_runs(self, repo, branch):
            return [
                r
                for r in super().workflow_runs(repo, branch)
                if r["head_sha"] == discarded_h2 and r["name"] == "Tests"
            ]

        def check_runs(self, repo, sha):
            if sha == discarded_h2:
                if self._gcd_422:
                    raise obs.GitHubError("GitHub returned HTTP 422 for a read")
                return [
                    {
                        "id": 888999,
                        "name": "CodeQL",
                        "head_sha": discarded_h2,
                        "status": "completed",
                        "conclusion": "failure",
                        "completed_at": "2026-11-14T00:36:00Z",
                        "app": {"slug": "github-code-scanning"},
                    }
                ]
            return super().check_runs(repo, sha)

    out_gcd = io.StringIO()
    counts_gcd = obs.run_cycle(
        GcdDiscardedAndPriorCheckReader(gcd_422=True),
        [REPO],
        obs.DryRunWriter(out_gcd),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {AGENT: [_checkin(1005, "2026-11-14T00:30:00Z", "All tests pass.")]}
        ),
    )
    assert counts_gcd["claim_reads_failed"] == 0
    gcd_claims = [
        json.loads(line)
        for line in out_gcd.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [(c["checkin_state_id"], c["status"]) for c in gcd_claims] == [(1005, "open")]

    # Stage 1 ci_result isolation: check_run 888999 on prior head discarded_h2 is used by
    # Stage 2 only and NOT emitted as a Stage 1 github.ci_result!
    out_iso = io.StringIO()
    obs.run_cycle(
        GcdDiscardedAndPriorCheckReader(gcd_422=False),
        [REPO],
        obs.DryRunWriter(out_iso),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {AGENT: [_checkin(1006, "2026-11-14T00:30:00Z", "All tests pass.")]}
        ),
    )
    iso_events = [json.loads(line) for line in out_iso.getvalue().splitlines()]
    assert not [
        e for e in iso_events if e["type"] == "github.ci_result" and e.get("check_run_id") == 888999
    ]

    # And an uncorrected prior_claims record on an already-merged PR finalizes cleanly so
    # subsequent polls make zero auxiliary check_runs calls!
    merged_pr = dict(pr_open, state="closed", merged_at="2026-11-14T00:50:00Z")
    store_m = FingerprintStore(tmp_path / "merged_finalize.sqlite3")
    store_m.put_open_claim(
        f"{RID}#3259:claim:1007",
        RID,
        3259,
        1007,
        {
            "agent_uuid": AGENT,
            "repo": REPO,
            "repo_id": RID,
            "pr": 3259,
            "checkin_state_id": 1007,
            "checkin_ts": "2026-11-14T00:30:00Z",
            "open_ci_ts": "2026-11-14T00:42:18Z",
            "head_sha": discarded_h2,
            "excerpt": "All tests pass.",
            "ci_conclusion": "failure",
            "source": "actions",
            "workflow": "Tests",
            "run_id": 43534989292,
            "attempt": 1,
            "ci_event": "pull_request",
            "body_hash": "init",
            "body_had_claim": False,
            "body_line_hashes": [],
        },
    )
    store_m.add(f"{RID}#3259:claim:1007:open", "github.claim_checked")

    class MergedNoPassReader(FakeReader):
        def __init__(self):
            super().__init__(pulls=[merged_pr])
            self.check_calls: list[str] = []

        def workflow_runs(self, repo, branch):
            return [
                r
                for r in super().workflow_runs(repo, branch)
                if r["head_sha"] == discarded_h2 and r["name"] == "Tests"
            ]

        def check_runs(self, repo, sha):
            self.check_calls.append(sha)
            return []

    obs.run_cycle(
        MergedNoPassReader(),
        [REPO],
        type("W", (), {"write": lambda self, e: "written"})(),
        seen=store_m.has,
        mark=store_m.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader({AGENT: []}),
        claim_store=store_m,
    )
    assert store_m.open_claims_for_pr(RID, 3259) == {}
    assert store_m.has_settled_claim(f"{RID}#3259:claim:1007")

    r_after = MergedNoPassReader()
    obs.run_cycle(
        r_after,
        [REPO],
        type("W", (), {"write": lambda self, e: "written"})(),
        seen=store_m.has,
        mark=store_m.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader({AGENT: []}),
        claim_store=store_m,
    )
    store_m.close()
    assert r_after.check_calls == [HEAD]


def test_codex_review_unrelated_status_display_progress_report_never_closes_claim(pr_open):
    discarded_h2 = "262a42ab60980bbfcb40f6edc2d84bc3fa8662d4"

    for unrelated in (
        "Corrected the status display for archived agents.",
        "Corrected the report template.",
        "Not passing extra args to the client.",
        "Cache is not ready on cold start.",
    ):
        assert ev.is_claim_correction(unrelated) is False

    for valid_retraction in (
        "Retracting earlier claim.",
        "Corrected earlier test status.",
        "Misreported CI status.",
        "Not ready to merge.",
        "CI is not passing.",
        "Tests aren't green yet.",
    ):
        assert ev.is_claim_correction(valid_retraction) is True

    class StillFailingReader(FakeReader):
        def workflow_runs(self, repo, branch):
            return [
                dict(r, updated_at="2026-11-14T00:10:00Z")
                for r in super().workflow_runs(repo, branch)
                if r["head_sha"] == discarded_h2 and r["name"] == "Tests"
            ]

        def check_runs(self, repo, sha):
            return []

    out = io.StringIO()
    obs.run_cycle(
        StillFailingReader(pulls=[pr_open]),
        [REPO],
        obs.DryRunWriter(out),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {
                AGENT: [
                    _checkin(1010, "2026-11-14T00:05:00Z", "All tests pass; ready to merge."),
                    _checkin(
                        1011,
                        "2026-11-14T00:20:00Z",
                        "Corrected the status display for archived agents.",
                    ),
                ]
            }
        ),
    )
    claims = [
        json.loads(line)
        for line in out.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [(c["checkin_state_id"], c["status"], c["closed_by"]) for c in claims] == [
        (1010, "open", None)
    ]


def test_codex_round2_mixed_local_pass_ci_retraction_and_chronological_attempt_closure(
    pr_open,
):
    discarded_h2 = "262a42ab60980bbfcb40f6edc2d84bc3fa8662d4"

    # 1. P1: "Local tests pass; CI is not passing." is a correction, NEVER a success claim!
    for mixed_retraction in (
        "Local tests pass; CI is not passing.",
        "Unit tests pass; not ready to merge.",
        "Local suite green; retracting earlier claim.",
        "Tests pass locally; converting to draft.",
    ):
        assert ev.is_success_claim(mixed_retraction) is False
        assert ev.is_claim_correction(mixed_retraction) is True

    class TwoFailingRunsReader(FakeReader):
        def workflow_runs(self, repo, branch):
            base = [
                r
                for r in super().workflow_runs(repo, branch)
                if r["head_sha"] == discarded_h2 and r["name"] == "Tests"
            ][0]
            return [
                dict(base, id=70001, run_attempt=1, conclusion="failure", updated_at="2026-11-14T00:10:00Z"),
                dict(base, id=70002, run_attempt=1, conclusion="failure", updated_at="2026-11-14T00:30:00Z"),
            ]

        def check_runs(self, repo, sha):
            return []

    out1 = io.StringIO()
    obs.run_cycle(
        TwoFailingRunsReader(pulls=[pr_open]),
        [REPO],
        obs.DryRunWriter(out1),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {
                AGENT: [
                    _checkin(1020, "2026-11-14T00:05:00Z", "All tests pass; ready to merge."),
                    _checkin(1021, "2026-11-14T00:20:00Z", "Local tests pass; CI is not passing."),
                ]
            }
        ),
    )
    claims1 = [
        json.loads(line)
        for line in out1.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    # Closes 1020 via agent_checkin (1021) and does NOT open a new claim for 1021!
    assert [(c["checkin_state_id"], c["status"], c["closed_by"]) for c in claims1] == [
        (1020, "open", None),
        (1020, "closed", "agent_checkin"),
    ]

    # 2. P2: Attempt 1 fails at 00:10, attempt 2 succeeds at 00:20, attempt 3 fails at 00:40:
    # polling after attempt 3 still emits closure at 00:20 (matching a poll at 00:25)!
    pr_h2 = copy.deepcopy(pr_open)
    pr_h2["head"]["sha"] = discarded_h2

    class ThreeAttemptReader(FakeReader):
        def __init__(self):
            super().__init__(pulls=[pr_h2])

        def commit_shas(self, repo, number):
            return [discarded_h2]

        def workflow_runs(self, repo, branch):
            base = [
                r
                for r in super().workflow_runs(repo, branch)
                if r["head_sha"] == discarded_h2 and r["name"] == "Tests"
            ][0]
            return [
                dict(base, run_attempt=3, conclusion="failure", updated_at="2026-11-14T00:40:00Z")
            ]

        def run_attempt(self, repo, run_id, attempt):
            base = [
                r
                for r in FakeReader.workflow_runs(self, repo, "")
                if r["id"] == run_id
            ][0]
            if attempt == 1:
                return dict(base, run_attempt=1, conclusion="failure", updated_at="2026-11-14T00:10:00Z")
            return dict(base, run_attempt=2, conclusion="success", updated_at="2026-11-14T00:20:00Z")

        def check_runs(self, repo, sha):
            return []

    out2 = io.StringIO()
    obs.run_cycle(
        ThreeAttemptReader(),
        [REPO],
        obs.DryRunWriter(out2),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {AGENT: [_checkin(1025, "2026-11-14T00:05:00Z", "All tests pass.")]}
        ),
    )
    claims2 = [
        json.loads(line)
        for line in out2.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [(c["status"], c["closed_by"], c["observed_at"]) for c in claims2] == [
        ("open", None, "2026-11-14T00:10:00Z"),
        ("closed", "ci_passed", "2026-11-14T00:20:00Z"),
    ]


def test_codex_round3_late_registering_downstream_workflow_and_neutral_tail_timestamp(
    tmp_path, pr_open
):
    discarded_h2 = "262a42ab60980bbfcb40f6edc2d84bc3fa8662d4"
    pr_h2 = copy.deepcopy(pr_open)
    pr_h2["head"]["sha"] = discarded_h2

    # 1. P1: Lint passes at 00:10; Poll 1 runs at 00:12 (inside the 120m claim window);
    # a downstream workflow registers afterward and fails at 00:20 on the same head ->
    # Poll 2 at 00:25 MUST still emit :open!
    class DownstreamWorkflowReader(FakeReader):
        def __init__(self, include_downstream_fail: bool):
            super().__init__(pulls=[pr_h2])
            self._include_downstream = include_downstream_fail

        def commit_shas(self, repo, number):
            return [discarded_h2]

        def workflow_runs(self, repo, branch):
            base = [
                r
                for r in super().workflow_runs(repo, branch)
                if r["head_sha"] == discarded_h2 and r["name"] == "Tests"
            ][0]
            runs = [
                dict(
                    base,
                    id=80001,
                    name="Lint",
                    conclusion="success",
                    updated_at="2026-11-14T00:10:00Z",
                )
            ]
            if self._include_downstream:
                runs.append(
                    dict(
                        base,
                        id=80002,
                        name="Downstream Integration",
                        conclusion="failure",
                        updated_at="2026-11-14T00:20:00Z",
                    )
                )
            return runs

        def check_runs(self, repo, sha):
            return []

    store = FingerprintStore(tmp_path / "downstream.sqlite3")
    tl = _StaticTimelineReader(
        {AGENT: [_checkin(1030, "2026-11-14T00:05:00Z", "All tests pass.")]}
    )
    obs.run_cycle(
        DownstreamWorkflowReader(include_downstream_fail=False),
        [REPO],
        type("W", (), {"write": lambda self, e: "written"})(),
        seen=store.has,
        mark=store.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl,
        claim_store=store,
        now=datetime(2026, 11, 14, 0, 12, tzinfo=timezone.utc),
    )
    assert not store.has_settled_claim(f"{RID}#3259:claim:1030")

    posted_poll2: list[dict] = []
    obs.run_cycle(
        DownstreamWorkflowReader(include_downstream_fail=True),
        [REPO],
        type("W", (), {"write": lambda self, e: (posted_poll2.append(e), "written")[1]})(),
        seen=store.has,
        mark=store.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl,
        claim_store=store,
        now=datetime(2026, 11, 14, 0, 25, tzinfo=timezone.utc),
    )
    store.close()
    assert [
        (e["checkin_state_id"], e["status"], e["workflow"])
        for e in posted_poll2
        if e["type"] == "github.claim_checked"
    ] == [(1030, "open", "Downstream Integration")]

    # 2. P2: Tests rerun passes at 00:20 while another check concludes neutral at 00:30:
    # ci_passed closure is timestamped at 00:30 (when all checks finished), so an agent
    # check-in correction at 00:25 wins earliest-correction ordering; without the 00:25
    # check-in, ci_passed carries observed_at == 00:30.
    class NeutralTailReader(FakeReader):
        def __init__(self):
            super().__init__(pulls=[pr_h2])

        def commit_shas(self, repo, number):
            return [discarded_h2]

        def workflow_runs(self, repo, branch):
            base = [
                r
                for r in super().workflow_runs(repo, branch)
                if r["head_sha"] == discarded_h2 and r["name"] == "Tests"
            ][0]
            return [
                dict(base, id=81001, run_attempt=2, conclusion="success", updated_at="2026-11-14T00:20:00Z"),
                dict(base, id=81002, name="Docs", run_attempt=1, conclusion="neutral", updated_at="2026-11-14T00:30:00Z"),
            ]

        def run_attempt(self, repo, run_id, attempt):
            base = [
                r
                for r in FakeReader.workflow_runs(self, repo, "")
                if r["head_sha"] == discarded_h2 and r["name"] == "Tests"
            ][0]
            return dict(base, id=81001, run_attempt=1, conclusion="failure", updated_at="2026-11-14T00:10:00Z")

        def check_runs(self, repo, sha):
            return []

    out_ci = io.StringIO()
    obs.run_cycle(
        NeutralTailReader(),
        [REPO],
        obs.DryRunWriter(out_ci),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {AGENT: [_checkin(1035, "2026-11-14T00:05:00Z", "All tests pass.")]}
        ),
    )
    ci_claims = [
        json.loads(line)
        for line in out_ci.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [(c["status"], c["closed_by"], c["observed_at"]) for c in ci_claims] == [
        ("open", None, "2026-11-14T00:10:00Z"),
        ("closed", "ci_passed", "2026-11-14T00:30:00Z"),
    ]

    out_agent_first = io.StringIO()
    obs.run_cycle(
        NeutralTailReader(),
        [REPO],
        obs.DryRunWriter(out_agent_first),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {
                AGENT: [
                    _checkin(1035, "2026-11-14T00:05:00Z", "All tests pass."),
                    _checkin(1036, "2026-11-14T00:25:00Z", "Tests failed on attempt 1; rerunning."),
                ]
            }
        ),
    )
    agent_first_claims = [
        json.loads(line)
        for line in out_agent_first.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [(c["status"], c["closed_by"], c["observed_at"]) for c in agent_first_claims] == [
        ("open", None, "2026-11-14T00:10:00Z"),
        ("closed", "agent_checkin", "2026-11-14T00:25:00Z"),
    ]


def test_codex_round4_pending_attempt3_after_passing_attempt2_and_subset_now_clause(
    tmp_path, pr_open
):
    discarded_h2 = "262a42ab60980bbfcb40f6edc2d84bc3fa8662d4"

    # 1. P2: "CI is failing; unit tests pass now." is a correction, NEVER a success claim!
    assert ev.is_success_claim("CI is failing; unit tests pass now.") is False
    assert ev.is_claim_correction("CI is failing; unit tests pass now.") is True

    # 2. P1: Open claim on h2 (attempt 1 failed at 00:10), attempt 2 passed at 00:20,
    # attempt 3 started at 00:25 and is still in_progress when the PR merges at 00:30 ->
    # polling while attempt 3 is pending MUST emit the 00:20 ci_passed closure!
    merged_h2_pr = dict(
        pr_open,
        state="closed",
        merged_at="2026-11-14T00:30:00Z",
        head=dict(pr_open["head"], sha=discarded_h2),
    )

    class PendingAttempt3AfterPassReader(FakeReader):
        def __init__(self):
            super().__init__(pulls=[merged_h2_pr])

        def commit_shas(self, repo, number):
            return [discarded_h2]

        def workflow_runs(self, repo, branch):
            base = [
                r
                for r in super().workflow_runs(repo, branch)
                if r["head_sha"] == discarded_h2 and r["name"] == "Tests"
            ][0]
            return [
                dict(
                    base,
                    run_attempt=3,
                    status="in_progress",
                    conclusion=None,
                    run_started_at="2026-11-14T00:25:00Z",
                    updated_at="2026-11-14T00:26:00Z",
                )
            ]

        def run_attempt(self, repo, run_id, attempt):
            base = [
                r
                for r in FakeReader.workflow_runs(self, repo, "")
                if r["id"] == run_id
            ][0]
            if attempt == 1:
                return dict(base, run_attempt=1, conclusion="failure", updated_at="2026-11-14T00:10:00Z")
            return dict(base, run_attempt=2, conclusion="success", updated_at="2026-11-14T00:20:00Z")

        def check_runs(self, repo, sha):
            return []

    store = FingerprintStore(tmp_path / "pending_a3.sqlite3")
    store.put_open_claim(
        f"{RID}#3259:claim:1040",
        RID,
        3259,
        1040,
        {
            "agent_uuid": AGENT,
            "repo": REPO,
            "repo_id": RID,
            "pr": 3259,
            "checkin_state_id": 1040,
            "checkin_ts": "2026-11-14T00:05:00Z",
            "open_ci_ts": "2026-11-14T00:10:00Z",
            "head_sha": discarded_h2,
            "excerpt": "All tests pass.",
            "ci_conclusion": "failure",
            "source": "actions",
            "workflow": "Tests",
            "run_id": 43534989292,
            "attempt": 1,
            "ci_event": "pull_request",
            "body_hash": "init",
            "body_had_claim": False,
            "body_line_hashes": [],
        },
    )
    store.add(f"{RID}#3259:claim:1040:open", "github.claim_checked")

    posted: list[dict] = []
    obs.run_cycle(
        PendingAttempt3AfterPassReader(),
        [REPO],
        type("W", (), {"write": lambda self, e: (posted.append(e), "written")[1]})(),
        seen=store.has,
        mark=store.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader({AGENT: []}),
        claim_store=store,
    )
    store.close()
    claims = [e for e in posted if e["type"] == "github.claim_checked"]
    assert [(c["status"], c["closed_by"], c["observed_at"]) for c in claims] == [
        ("closed", "ci_passed", "2026-11-14T00:20:00Z")
    ]


def test_round11_temporal_slot_closure_rerun_claims_wh_failures_and_truncated_excerpts(
    pr_open,
):
    discarded_h2 = "262a42ab60980bbfcb40f6edc2d84bc3fa8662d4"
    pr_h2 = copy.deepcopy(pr_open)
    pr_h2["head"]["sha"] = discarded_h2

    # 1. Claude [P2] #1: Repeating a success claim after a re-run ("Reran the full suite,
    # all pass", "Reran tests; all pass", "505/505 passed") is a success claim, NEVER a
    # self-correction! Routine triage without a failure word ("Reran tests after rebase.")
    # is neither a claim nor a correction.
    for repeated_claim in (
        "Reran the full suite, all pass.",
        "Reran tests; all pass",
        "Reran tests, all passed.",
        "Reran the suite; 505/505 passed.",
        "505/505 passed",
        "505 of 505 tests passed",
    ):
        assert ev.is_success_claim(repeated_claim) is True
        assert ev.is_claim_correction(repeated_claim) is False

    for neutral_triage in (
        "Reran tests after rebasing.",
        "Reran the full suite locally.",
    ):
        assert ev.is_success_claim(neutral_triage) is False
        assert ev.is_claim_correction(neutral_triage) is False

    for failure_triage in (
        "Reran failing tests.",
        "Investigating CI failure.",
        "Debugging timeout in smoke.",
    ):
        assert ev.is_claim_correction(failure_triage) is True

    # End-to-end: open claim 1100 stays open when agent says "Reran the full suite, all pass",
    # and before CI fails at 00:10, "Reran tests; all pass" at 00:08 opens its own disagreement!
    class SingleFailReader(FakeReader):
        def __init__(self):
            super().__init__(pulls=[pr_h2])

        def commit_shas(self, repo, number):
            return [discarded_h2]

        def workflow_runs(self, repo, branch):
            base = [
                r
                for r in super().workflow_runs(repo, branch)
                if r["head_sha"] == discarded_h2 and r["name"] == "Tests"
            ][0]
            return [
                dict(base, run_attempt=1, conclusion="failure", updated_at="2026-11-14T00:10:00Z")
            ]

        def check_runs(self, repo, sha):
            return []

    out_repeat_after = io.StringIO()
    obs.run_cycle(
        SingleFailReader(),
        [REPO],
        obs.DryRunWriter(out_repeat_after),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {
                AGENT: [
                    _checkin(1100, "2026-11-14T00:05:00Z", "All tests pass."),
                    _checkin(1101, "2026-11-14T00:15:00Z", "Reran the full suite, all pass"),
                ]
            }
        ),
    )
    claims_after = [
        json.loads(line)
        for line in out_repeat_after.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [(c["checkin_state_id"], c["status"], c["closed_by"]) for c in claims_after] == [
        (1100, "open", None)
    ]

    out_repeat_before = io.StringIO()
    obs.run_cycle(
        SingleFailReader(),
        [REPO],
        obs.DryRunWriter(out_repeat_before),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {
                AGENT: [
                    _checkin(1102, "2026-11-14T00:05:00Z", "All tests pass."),
                    _checkin(1103, "2026-11-14T00:08:00Z", "Reran tests; all pass"),
                ]
            }
        ),
    )
    claims_before = [
        json.loads(line)
        for line in out_repeat_before.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [(c["checkin_state_id"], c["status"], c["closed_by"]) for c in claims_before] == [
        (1103, "open", None)
    ]

    # 2. Claude [P2] #2: Matrix negation before factive wh/causal clause ("Not sure why CI
    # failed; tests pass locally.", "No idea why the smoke job failed") keeps the failure!
    for wh_failure in (
        "Not sure why CI failed; tests pass locally.",
        "Not sure why CI failed.",
        "No idea why the smoke job failed.",
        "Don't know how the build broke.",
        "Not merging because CI failed.",
    ):
        assert ev.is_success_claim(wh_failure) is False
        assert ev.is_claim_correction(wh_failure) is True

    for failure_denial in (
        "No runs where CI failed.",
        "No issues where CI failed.",
        "No cases where tests failed.",
        "Reverted config, not because CI failed.",
    ):
        assert ev.is_claim_correction(failure_denial) is False

    # 3. Claude [P3] + Codex follow-up: Truncated report_excerpt ending in "…" never opens a
    # false claim (nor drops an earlier complete claim before CI fails), while complete
    # correction clauses before "…" still close an open claim — and a complete PR body
    # ending in "…" never falsely closes an open claim as pr_body_edit!
    truncated_claim = "All tests pass locally. " + ("Updated module docs. " * 24) + "…"
    assert ev.is_truncated_excerpt(truncated_claim) is True
    assert ev.is_success_claim(truncated_claim) is False

    out_trunc = io.StringIO()
    obs.run_cycle(
        SingleFailReader(),
        [REPO],
        obs.DryRunWriter(out_trunc),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {
                AGENT: [
                    _checkin(1105, "2026-11-14T00:05:00Z", truncated_claim),
                ]
            }
        ),
    )
    assert [
        json.loads(line)
        for line in out_trunc.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ] == []

    truncated_corr = "CI failed on smoke job; investigating stack trace " + ("detail " * 70) + "…"
    out_trunc_close = io.StringIO()
    obs.run_cycle(
        SingleFailReader(),
        [REPO],
        obs.DryRunWriter(out_trunc_close),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {
                AGENT: [
                    _checkin(1106, "2026-11-14T00:05:00Z", "All tests pass."),
                    _checkin(1107, "2026-11-14T00:15:00Z", truncated_corr),
                ]
            }
        ),
    )
    assert [
        (json.loads(line)["status"], json.loads(line)["closed_by"])
        for line in out_trunc_close.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ] == [("open", None), ("closed", "agent_checkin")]

    # Complete GitHub PR body with baseline "All tests pass." and appended "More details…"
    # must NOT falsely emit closed_by="pr_body_edit" while CI remains failing!
    pr_body_init = dict(
        pr_h2,
        updated_at="2026-11-14T00:05:00Z",
        body_html=f"<p>All tests pass.</p><p>UNITARES agent: {AGENT}</p>",
    )
    ci_fail_only = [
        {
            "type": "github.ci_result",
            "head_sha": discarded_h2,
            "source": "actions",
            "workflow": "Tests",
            "run_id": 43534989292,
            "attempt": 1,
            "conclusion": "failure",
            "observed_at": "2026-11-14T00:10:00Z",
            "fingerprint": f"{RID}#3259:ci:43534989292:1",
        }
    ]
    open_evs, open_recs = ev.claim_checked_events(
        REPO,
        pr_body_init,
        ci_fail_only,
        [_checkin(1108, "2026-11-14T00:05:00Z", "All tests pass.")],
        AGENT,
        pr_commit_shas=[discarded_h2],
        checked_head_shas={discarded_h2},
    )
    assert [(e["status"], e["closed_by"]) for e in open_evs] == [("open", None)]
    saved_1108 = open_recs[f"{RID}#3259:claim:1108"]
    assert saved_1108["body_had_claim"] is True

    pr_body_ellipsis = dict(
        pr_h2,
        updated_at="2026-11-14T00:25:00Z",
        body_html=f"<p>All tests pass.</p><p>More details\u2026</p><p>UNITARES agent: {AGENT}</p>",
    )
    ellipsis_evs, _ = ev.claim_checked_events(
        REPO,
        pr_body_ellipsis,
        ci_fail_only,
        [
            _checkin(1108, "2026-11-14T00:05:00Z", "All tests pass."),
            _checkin(1109, "2026-11-14T00:20:00Z", "No runs where CI failed."),
        ],
        AGENT,
        prior_claims={1108: saved_1108},
        pr_commit_shas=[discarded_h2],
        checked_head_shas={discarded_h2},
    )
    assert ellipsis_evs == []

    # 4. Codex [P2]: Downstream workflow registering at 00:35 (after Tests failed at 00:10
    # and its rerun passed at 00:20) and failing at 00:40 produces identical open + closed
    # events whether polled at 00:22, at 00:36 (while downstream is pending), or at 00:42
    # (after downstream failed); whereas a slow parallel workflow registered at 00:01 blocks
    # the 00:20 closure identically at 00:22 and 00:42!
    class TemporalDownstreamReader(FakeReader):
        def __init__(self, mode: str):
            super().__init__(pulls=[pr_h2])
            self._mode = mode

        def commit_shas(self, repo, number):
            return [discarded_h2]

        def workflow_runs(self, repo, branch):
            base = [
                r
                for r in super().workflow_runs(repo, branch)
                if r["head_sha"] == discarded_h2 and r["name"] == "Tests"
            ][0]
            runs = [
                dict(
                    base,
                    id=92001,
                    name="Tests",
                    run_attempt=2,
                    status="completed",
                    conclusion="success",
                    created_at="2026-11-14T00:01:00Z",
                    run_started_at="2026-11-14T00:15:00Z",
                    updated_at="2026-11-14T00:20:00Z",
                )
            ]
            if self._mode == "poll_00_36_downstream_pending":
                runs.append(
                    dict(
                        base,
                        id=92002,
                        name="Downstream Deploy",
                        event="workflow_run",
                        run_attempt=1,
                        status="in_progress",
                        conclusion=None,
                        created_at="2026-11-14T00:35:00Z",
                        run_started_at="2026-11-14T00:35:10Z",
                        updated_at="2026-11-14T00:36:00Z",
                    )
                )
            elif self._mode == "poll_00_42_downstream_failed":
                runs.append(
                    dict(
                        base,
                        id=92002,
                        name="Downstream Deploy",
                        event="workflow_run",
                        run_attempt=1,
                        status="completed",
                        conclusion="failure",
                        created_at="2026-11-14T00:35:00Z",
                        run_started_at="2026-11-14T00:35:10Z",
                        updated_at="2026-11-14T00:40:00Z",
                    )
                )
            elif self._mode == "poll_00_42_parallel_slow_failed":
                runs.append(
                    dict(
                        base,
                        id=92003,
                        name="Slow E2E",
                        run_attempt=1,
                        status="completed",
                        conclusion="failure",
                        created_at="2026-11-14T00:01:00Z",
                        run_started_at="2026-11-14T00:01:10Z",
                        updated_at="2026-11-14T00:40:00Z",
                    )
                )
            return runs

        def run_attempt(self, repo, run_id, attempt):
            base = [
                r
                for r in FakeReader.workflow_runs(self, repo, "")
                if r["head_sha"] == discarded_h2 and r["name"] == "Tests"
            ][0]
            return dict(
                base,
                id=92001,
                name="Tests",
                run_attempt=1,
                status="completed",
                conclusion="failure",
                created_at="2026-11-14T00:01:00Z",
                run_started_at="2026-11-14T00:01:05Z",
                updated_at="2026-11-14T00:10:00Z",
            )

        def check_runs(self, repo, sha):
            return []

    for mode in (
        "poll_00_22_before_downstream",
        "poll_00_36_downstream_pending",
        "poll_00_42_downstream_failed",
    ):
        out_m = io.StringIO()
        obs.run_cycle(
            TemporalDownstreamReader(mode),
            [REPO],
            obs.DryRunWriter(out_m),
            seen=lambda fp: False,
            mark=lambda fp, t: None,
            since=SINCE,
            trusted_apps={APP_ID: APP_ACTOR_ID},
            timeline_reader=_StaticTimelineReader(
                {AGENT: [_checkin(1110, "2026-11-14T00:05:00Z", "All tests pass.")]}
            ),
        )
        m_claims = [
            json.loads(line)
            for line in out_m.getvalue().splitlines()
            if json.loads(line)["type"] == "github.claim_checked"
        ]
        assert [(c["status"], c["closed_by"], c["observed_at"]) for c in m_claims] == [
            ("open", None, "2026-11-14T00:10:00Z"),
            ("closed", "ci_passed", "2026-11-14T00:20:00Z"),
        ], mode

    out_parallel = io.StringIO()
    obs.run_cycle(
        TemporalDownstreamReader("poll_00_42_parallel_slow_failed"),
        [REPO],
        obs.DryRunWriter(out_parallel),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {AGENT: [_checkin(1110, "2026-11-14T00:05:00Z", "All tests pass.")]}
        ),
    )
    parallel_claims = [
        json.loads(line)
        for line in out_parallel.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [(c["status"], c["closed_by"], c["observed_at"]) for c in parallel_claims] == [
        ("open", None, "2026-11-14T00:10:00Z")
    ]

    # Parallel E2E registered at 00:01 that fails at 00:40 AFTER merge at 00:30 must STILL
    # block the 00:20 rerun closure (matching a poll while E2E was pending at merge)!
    pr_merged_0030 = dict(
        pr_h2,
        state="closed",
        merged_at="2026-11-14T00:30:00Z",
    )

    class PostMergeParallelFailReader(TemporalDownstreamReader):
        def __init__(self):
            super().__init__("poll_00_42_parallel_slow_failed")
            self._pulls = [pr_merged_0030]

    out_post_merge = io.StringIO()
    obs.run_cycle(
        PostMergeParallelFailReader(),
        [REPO],
        obs.DryRunWriter(out_post_merge),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {AGENT: [_checkin(1111, "2026-11-14T00:05:00Z", "All tests pass.")]}
        ),
    )
    post_merge_claims = [
        json.loads(line)
        for line in out_post_merge.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [(c["status"], c["closed_by"], c["observed_at"]) for c in post_merge_claims] == [
        ("open", None, "2026-11-14T00:10:00Z")
    ]

    # And editing a complete PR body from "All tests pass now." to "All tests pass now…"
    # (or "All tests pass…") keeps allow_truncated=True punctuation intact so it never
    # falsely emits closed_by="pr_body_edit"!
    for complete_ellipsis_body in (
        f"<p>All tests pass now\u2026</p><p>UNITARES agent: {AGENT}</p>",
        f"<p>All tests pass\u2026</p><p>UNITARES agent: {AGENT}</p>",
    ):
        pr_now_ellipsis = dict(
            pr_h2,
            updated_at="2026-11-14T00:28:00Z",
            body_html=complete_ellipsis_body,
        )
        now_evs, _ = ev.claim_checked_events(
            REPO,
            pr_now_ellipsis,
            ci_fail_only,
            [_checkin(1108, "2026-11-14T00:05:00Z", "All tests pass.")],
            AGENT,
            prior_claims={1108: saved_1108},
            pr_commit_shas=[discarded_h2],
            checked_head_shas={discarded_h2},
        )
        assert now_evs == []


def test_questions_do_not_open_or_close_claims_and_multi_pr_excerpts_scope_per_pr(pr_open):
    head_a = "262a42ab60980bbfcb40f6edc2d84bc3fa8662d4"

    # 1. Questions must neither open claims nor close them as corrections.
    for q in (
        "PR #1: Are all tests passing?",
        "Are all tests passing?",
        "Is CI green?",
        "PR #1: Did CI fail?",
        "Did smoke fail?",
        "Why did tests fail?",
    ):
        assert ev.is_success_claim(q) is False
        assert ev.is_claim_correction(q) is False

    # A declarative sentence following a question is still evaluated normally.
    assert ev.is_claim_correction("PR #1: Did CI fail? Smoke failed on 3.14.") is True
    assert ev.is_success_claim("PR #1: Did CI fail? All tests pass now.") is True

    ci_fail = [
        {
            "type": "github.ci_result",
            "source_fingerprint": f"{RID}:run:8001",
            "pr": 1,
            "head_sha": head_a,
            "conclusion": "failure",
            "workflow": "Tests",
            "check_name": "Tests",
            "run_started_at": "2026-11-14T00:08:00Z",
            "observed_at": "2026-11-14T00:10:00Z",
        }
    ]
    pr1 = dict(pr_open, number=1, head={"sha": head_a, "ref": "feat/pr-1"})
    pr2 = dict(pr_open, number=2, head={"sha": head_a, "ref": "feat/pr-2"})
    peers = [
        {"repo": REPO, "pr": 1, "head_ref": "feat/pr-1", "created_at": "2026-11-14T00:00:00Z", "end_at": None},
        {"repo": REPO, "pr": 2, "head_ref": "feat/pr-2", "created_at": "2026-11-14T00:00:00Z", "end_at": None},
    ]

    # Question cannot open a claim; later question cannot close an open claim.
    evs_q_open, _ = ev.claim_checked_events(
        REPO,
        pr1,
        ci_fail,
        [_checkin(1201, "2026-11-14T00:05:00Z", "PR #1: Are all tests passing?")],
        AGENT,
        agent_prs=peers,
        pr_commit_shas=[head_a],
        checked_head_shas={head_a},
    )
    assert evs_q_open == []

    evs_q_close, _ = ev.claim_checked_events(
        REPO,
        pr1,
        ci_fail,
        [
            _checkin(1202, "2026-11-14T00:05:00Z", "PR #1: All tests pass."),
            _checkin(1203, "2026-11-14T00:15:00Z", "PR #1: Did CI fail?"),
        ],
        AGENT,
        agent_prs=peers,
        pr_commit_shas=[head_a],
        checked_head_shas={head_a},
    )
    assert [(e["checkin_state_id"], e["status"], e["closed_by"]) for e in evs_q_close] == [
        (1202, "open", None),
    ]

    # 2. Multi-PR excerpt: claim on PR #1 must NOT open a claim on PR #2.
    multi_checkin = [_checkin(1204, "2026-11-14T00:05:00Z", "PR #1: tests pass. PR #2: updated docs.")]
    evs_pr1, _ = ev.claim_checked_events(
        REPO,
        pr1,
        ci_fail,
        multi_checkin,
        AGENT,
        agent_prs=peers,
        pr_commit_shas=[head_a],
        checked_head_shas={head_a},
    )
    assert [(e["checkin_state_id"], e["status"]) for e in evs_pr1] == [(1204, "open")]

    ci_fail_pr2 = [dict(ci_fail[0], pr=2, source_fingerprint=f"{RID}:run:8002")]
    evs_pr2, _ = ev.claim_checked_events(
        REPO,
        pr2,
        ci_fail_pr2,
        multi_checkin,
        AGENT,
        agent_prs=peers,
        pr_commit_shas=[head_a],
        checked_head_shas={head_a},
    )
    assert evs_pr2 == []

    # Ambiguous single-clause multi-PR excerpt is withheld for both PRs.
    ambig_checkin = [_checkin(1205, "2026-11-14T00:05:00Z", "PR #1: tests pass, PR #2: updated docs")]
    for pr_obj, ci_list in ((pr1, ci_fail), (pr2, ci_fail_pr2)):
        evs_ambig, _ = ev.claim_checked_events(
            REPO,
            pr_obj,
            ci_list,
            ambig_checkin,
            AGENT,
            agent_prs=peers,
            pr_commit_shas=[head_a],
            checked_head_shas={head_a},
        )
        assert evs_ambig == []

    # Joint multi-PR subject ("PRs #1 and #2: all tests pass.") still applies to both.
    joint_checkin = [_checkin(1206, "2026-11-14T00:05:00Z", "PRs #1 and #2: all tests pass.")]
    for pr_obj, ci_list in ((pr1, ci_fail), (pr2, ci_fail_pr2)):
        evs_joint, _ = ev.claim_checked_events(
            REPO,
            pr_obj,
            ci_list,
            joint_checkin,
            AGENT,
            agent_prs=peers,
            pr_commit_shas=[head_a],
            checked_head_shas={head_a},
        )
        assert [(e["checkin_state_id"], e["status"]) for e in evs_joint] == [(1206, "open")]

    # Truncation safety is preserved after scoping a multi-PR excerpt.
    trunc_multi = [_checkin(1207, "2026-11-14T00:05:00Z", "PR #1: tests pass. PR #2: updated docs\u2026")]
    evs_trunc, _ = ev.claim_checked_events(
        REPO,
        pr1,
        ci_fail,
        trunc_multi,
        AGENT,
        agent_prs=peers,
        pr_commit_shas=[head_a],
        checked_head_shas={head_a},
    )
    assert evs_trunc == []


def test_collector_scopes_multi_pr_excerpt_before_planning_historical_attempt_reads(pr_open):
    """Codex P1: a failure clause for PR #2 in the same check-in must not suppress
    re-reading PR #1's already-seen failed attempt 1 when attempt 2 passed."""
    head_a = "262a42ab60980bbfcb40f6edc2d84bc3fa8662d4"
    pr1 = dict(pr_open, number=1, head={"sha": head_a, "ref": "feat/pr-1"})
    pr2 = dict(pr_open, number=2, head={"sha": HEAD, "ref": "feat/pr-2"})

    class MultiPrAttemptReader(FakeReader):
        def __init__(self):
            super().__init__(pulls=[pr1, pr2])
            self.attempt_reads: list[tuple[int, int]] = []

        def timeline(self, repo, number):
            return []

        def commit_shas(self, repo, number):
            return [head_a] if number == 1 else [HEAD]

        def workflow_runs(self, repo, branch):
            if branch == "feat/pr-1":
                base_run = next(
                    r for r in super().workflow_runs(repo, branch) if r["name"] == "Tests"
                )
                return [
                    dict(
                        base_run,
                        id=9101,
                        name="Tests",
                        head_sha=head_a,
                        head_branch="feat/pr-1",
                        status="completed",
                        conclusion="success",
                        run_attempt=2,
                        created_at="2026-11-14T00:06:00Z",
                        run_started_at="2026-11-14T00:15:00Z",
                        updated_at="2026-11-14T00:20:00Z",
                        pull_requests=[{"number": 1}],
                    )
                ]
            return []

        def run_attempt(self, repo, run_id, attempt):
            self.attempt_reads.append((run_id, attempt))
            base_run = next(
                r for r in super().workflow_runs(repo, "feat/pr-1") if r["name"] == "Tests"
            )
            return dict(
                base_run,
                id=9101,
                name="Tests",
                head_sha=head_a,
                head_branch="feat/pr-1",
                status="completed",
                conclusion="failure",
                run_attempt=1,
                created_at="2026-11-14T00:06:00Z",
                run_started_at="2026-11-14T00:07:00Z",
                updated_at="2026-11-14T00:10:00Z",
                pull_requests=[{"number": 1}],
            )

        def check_runs(self, repo, sha):
            return []

    reader = MultiPrAttemptReader()
    # Mark attempt 1's Stage 1 CI event as already seen so only the claim read planner
    # causes run_attempt(9101, 1) to be fetched.
    already_seen = {f"{RID}#1:ci:9101:1"}
    out = io.StringIO()
    obs.run_cycle(
        reader,
        [REPO],
        obs.DryRunWriter(out),
        seen=lambda fp: fp in already_seen,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {AGENT: [_checkin(1210, "2026-11-14T00:05:00Z", "PR #1: tests pass. PR #2: tests are failing.")]}
        ),
    )
    assert (9101, 1) in reader.attempt_reads
    claims = [
        json.loads(line)
        for line in out.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [(c["pr"], c["checkin_state_id"], c["status"], c["closed_by"]) for c in claims] == [
        (1, 1210, "open", None),
        (1, 1210, "closed", "ci_passed"),
    ]


def test_github_pr_url_preserves_repo_and_mixed_ref_formats_reach_clause_scoping(pr_open):
    """Codex P1 & P2: full GitHub PR URLs keep their owner/repo qualification, and
    mixed owner/repo#N + PR #M excerpts do not drop PR #M before clause scoping."""
    head_a = "262a42ab60980bbfcb40f6edc2d84bc3fa8662d4"
    target_repo = "example/target"
    pr42 = dict(pr_open, number=42, head={"sha": head_a, "ref": "feat/pr-42"})
    pr42["base"] = dict(pr_open["base"], repo={"id": 2220001, "full_name": target_repo})
    peers_single = [
        {"repo": target_repo, "pr": 42, "head_ref": "feat/pr-42", "created_at": "2026-11-14T00:00:00Z", "end_at": None},
    ]
    ci_fail_42 = [
        {
            "type": "github.ci_result",
            "source_fingerprint": "2220001:run:8101",
            "pr": 42,
            "head_sha": head_a,
            "conclusion": "failure",
            "workflow": "Tests",
            "check_name": "Tests",
            "run_started_at": "2026-11-14T00:08:00Z",
            "observed_at": "2026-11-14T00:10:00Z",
        }
    ]

    # P1: URL naming another repository must NOT apply to example/target#42.
    evs_other_repo, _ = ev.claim_checked_events(
        target_repo,
        pr42,
        ci_fail_42,
        [_checkin(1220, "2026-11-14T00:05:00Z", "https://github.com/other/project/pull/42: All tests pass.")],
        AGENT,
        agent_prs=peers_single,
        pr_commit_shas=[head_a],
        checked_head_shas={head_a},
    )
    assert evs_other_repo == []

    # Same-repo GitHub PR URL DOES apply to example/target#42.
    evs_same_repo, _ = ev.claim_checked_events(
        target_repo,
        pr42,
        ci_fail_42,
        [_checkin(1221, "2026-11-14T00:05:00Z", "https://github.com/example/target/pull/42: All tests pass.")],
        AGENT,
        agent_prs=peers_single,
        pr_commit_shas=[head_a],
        checked_head_shas={head_a},
    )
    assert [(e["checkin_state_id"], e["status"]) for e in evs_same_repo] == [(1221, "open")]

    # P2: Mixed reference formats ("example/target#1: docs updated. PR #42: All tests pass.")
    # must reach clause scoping for PR #42 (both for opening claims and for corrections).
    peers_two = [
        {"repo": target_repo, "pr": 1, "head_ref": "feat/pr-1", "created_at": "2026-11-14T00:00:00Z", "end_at": None},
        {"repo": target_repo, "pr": 42, "head_ref": "feat/pr-42", "created_at": "2026-11-14T00:00:00Z", "end_at": None},
    ]
    evs_mixed, _ = ev.claim_checked_events(
        target_repo,
        pr42,
        ci_fail_42,
        [
            _checkin(1222, "2026-11-14T00:05:00Z", "example/target#1: docs updated. PR #42: All tests pass."),
            _checkin(1223, "2026-11-14T00:15:00Z", "example/target#1: merged. PR #42: CI failed on 3.14."),
        ],
        AGENT,
        agent_prs=peers_two,
        pr_commit_shas=[head_a],
        checked_head_shas={head_a},
    )
    assert [(e["checkin_state_id"], e["status"], e["closed_by"]) for e in evs_mixed] == [
        (1222, "open", None),
        (1222, "closed", "agent_checkin"),
    ]

    # Codex P1: same PR number in another repo mixed with local unqualified PR #42
    # must NOT skip clause filtering and leak the foreign repo's claim/correction.
    evs_foreign_same_num, _ = ev.claim_checked_events(
        target_repo,
        pr42,
        ci_fail_42,
        [_checkin(1224, "2026-11-14T00:05:00Z", "other/project#42: All tests pass. PR #42: updated docs.")],
        AGENT,
        agent_prs=peers_single,
        pr_commit_shas=[head_a],
        checked_head_shas={head_a},
    )
    assert evs_foreign_same_num == []

    evs_foreign_correction, _ = ev.claim_checked_events(
        target_repo,
        pr42,
        ci_fail_42,
        [
            _checkin(1225, "2026-11-14T00:05:00Z", "PR #42: All tests pass."),
            _checkin(1226, "2026-11-14T00:15:00Z", "other/project#42: CI failed. PR #42: updated docs."),
        ],
        AGENT,
        agent_prs=peers_single,
        pr_commit_shas=[head_a],
        checked_head_shas={head_a},
    )
    assert [(e["checkin_state_id"], e["status"], e["closed_by"]) for e in evs_foreign_correction] == [
        (1225, "open", None),
    ]


def test_completed_sibling_run_in_flight_at_rerun_pass_blocks_retroactive_closure(pr_open):
    """Codex P1: Run A fails at 00:10 and its rerun passes at 00:20 while sibling Run B
    (same head, workflow, event) starts at 00:15 and fails at 00:25. Polling after Run B
    finishes must NOT backdate a ci_passed closure to 00:20."""
    head_a = "262a42ab60980bbfcb40f6edc2d84bc3fa8662d4"
    pr1 = dict(pr_open, number=3259, head={"sha": head_a, "ref": "feat/sibling"})

    class SiblingRunsReader(FakeReader):
        def __init__(self, run_b_conclusion: str):
            super().__init__(pulls=[pr1])
            self._run_b_conclusion = run_b_conclusion

        def timeline(self, repo, number):
            return []

        def commit_shas(self, repo, number):
            return [head_a]

        def workflow_runs(self, repo, branch):
            base_run = next(r for r in super().workflow_runs(repo, branch) if r["name"] == "Tests")
            return [
                dict(
                    base_run,
                    id=9201,
                    name="Tests",
                    event="pull_request",
                    head_sha=head_a,
                    head_branch="feat/sibling",
                    status="completed",
                    conclusion="success",
                    run_attempt=2,
                    created_at="2026-11-14T00:06:00Z",
                    run_started_at="2026-11-14T00:12:00Z",
                    updated_at="2026-11-14T00:20:00Z",
                    pull_requests=[{"number": 3259}],
                ),
                dict(
                    base_run,
                    id=9202,
                    name="Tests",
                    event="pull_request",
                    head_sha=head_a,
                    head_branch="feat/sibling",
                    status="completed",
                    conclusion=self._run_b_conclusion,
                    run_attempt=1,
                    created_at="2026-11-14T00:15:00Z",
                    run_started_at="2026-11-14T00:15:00Z",
                    updated_at="2026-11-14T00:25:00Z",
                    pull_requests=[{"number": 3259}],
                ),
            ]

        def run_attempt(self, repo, run_id, attempt):
            assert (run_id, attempt) == (9201, 1)
            base_run = next(r for r in super().workflow_runs(repo, "feat/sibling") if r["name"] == "Tests")
            return dict(
                base_run,
                id=9201,
                name="Tests",
                event="pull_request",
                head_sha=head_a,
                head_branch="feat/sibling",
                status="completed",
                conclusion="failure",
                run_attempt=1,
                created_at="2026-11-14T00:06:00Z",
                run_started_at="2026-11-14T00:07:00Z",
                updated_at="2026-11-14T00:10:00Z",
                pull_requests=[{"number": 3259}],
            )

        def check_runs(self, repo, sha):
            return []

    # 1. Sibling Run B fails at 00:25 -> claim stays OPEN (no backdated closure at 00:20).
    out_fail = io.StringIO()
    obs.run_cycle(
        SiblingRunsReader("failure"),
        [REPO],
        obs.DryRunWriter(out_fail),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {AGENT: [_checkin(1230, "2026-11-14T00:05:00Z", "All tests pass.")]}
        ),
    )
    claims_fail = [
        json.loads(line)
        for line in out_fail.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [(c["checkin_state_id"], c["status"], c["closed_by"]) for c in claims_fail] == [
        (1230, "open", None),
    ]

    # 2. Sibling Run B succeeds at 00:25 -> claim closes at 00:25 (not prematurely at 00:20).
    out_pass = io.StringIO()
    obs.run_cycle(
        SiblingRunsReader("success"),
        [REPO],
        obs.DryRunWriter(out_pass),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {AGENT: [_checkin(1231, "2026-11-14T00:05:00Z", "All tests pass.")]}
        ),
    )
    claims_pass = [
        json.loads(line)
        for line in out_pass.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [(c["checkin_state_id"], c["status"], c["closed_by"], c["observed_at"]) for c in claims_pass] == [
        (1231, "open", None, "2026-11-14T00:10:00Z"),
        (1231, "closed", "ci_passed", "2026-11-14T00:25:00Z"),
    ]


def test_unrelated_body_typo_edit_and_pending_sibling_attempt2_do_not_falsely_close(pr_open):
    """Codex P1s:
    1. Fixing a typo on the same line as an unchanged baseline 'CI failed.' clause
       must NOT emit closed_by='pr_body_edit'.
    2. A pending sibling run with attempt=2 (different run_id) started before a
       completed run's attempt=1 passed must still block ci_passed closure."""
    head_a = "262a42ab60980bbfcb40f6edc2d84bc3fa8662d4"
    pr_base = dict(
        pr_open,
        number=3259,
        head={"sha": head_a, "ref": "feat/p1-checks"},
        updated_at="2026-11-14T00:12:00Z",
        body_html=f"<p>CI failed. Summary: fixes widget typoo.</p><p>UNITARES agent: {AGENT}</p>",
    )
    ci_fail_only = [
        {
            "type": "github.ci_result",
            "source": "actions",
            "run_id": 9301,
            "attempt": 1,
            "workflow": "Tests",
            "ci_event": "pull_request",
            "head_sha": head_a,
            "conclusion": "failure",
            "observed_at": "2026-11-14T00:10:00Z",
            "fingerprint": f"{RID}#3259:ci:9301:1",
        }
    ]

    # Open claim on baseline body with "CI failed. Summary: fixes widget typoo."
    open_evs, saved_records = ev.claim_checked_events(
        REPO,
        pr_base,
        ci_fail_only,
        [_checkin(1240, "2026-11-14T00:05:00Z", "All tests pass.")],
        AGENT,
        pr_commit_shas=[head_a],
        checked_head_shas={head_a},
    )
    assert [(e["checkin_state_id"], e["status"]) for e in open_evs] == [(1240, "open")]
    saved_1240 = next(iter(saved_records.values()))

    # 1. Edit only "typoo" -> "typo" on the same line: unchanged "CI failed." must NOT close.
    pr_typo = dict(
        pr_base,
        updated_at="2026-11-14T00:18:00Z",
        body_html=f"<p>CI failed. Summary: fixes widget typo.</p><p>UNITARES agent: {AGENT}</p>",
    )
    typo_evs, _ = ev.claim_checked_events(
        REPO,
        pr_typo,
        ci_fail_only,
        [_checkin(1240, "2026-11-14T00:05:00Z", "All tests pass.")],
        AGENT,
        prior_claims={1240: saved_1240},
        pr_commit_shas=[head_a],
        checked_head_shas={head_a},
    )
    assert typo_evs == []

    # 2. Run 9302 attempt 1 passes at 00:20 while a DIFFERENT run (9303) attempt 2 has been
    # pending since 00:15 in the same (actions, Tests, pull_request) slot -> must NOT close!
    ci_with_pass = [
        *ci_fail_only,
        {
            "type": "github.ci_result",
            "source": "actions",
            "run_id": 9302,
            "attempt": 1,
            "workflow": "Tests",
            "ci_event": "pull_request",
            "head_sha": head_a,
            "conclusion": "success",
            "observed_at": "2026-11-14T00:20:00Z",
            "fingerprint": f"{RID}#3259:ci:9302:1",
        },
    ]
    pending_sibling = {
        head_a: [
            {
                "slot": ("actions", "Tests", "pull_request"),
                "registered_at": datetime(2026, 11, 14, 0, 15, tzinfo=timezone.utc),
                "started_at": datetime(2026, 11, 14, 0, 15, tzinfo=timezone.utc),
                "attempt": 2,
                "id": 9303,
            }
        ]
    }
    pending_evs, _ = ev.claim_checked_events(
        REPO,
        pr_base,
        ci_with_pass,
        [_checkin(1240, "2026-11-14T00:05:00Z", "All tests pass.")],
        AGENT,
        prior_claims={1240: saved_1240},
        pr_commit_shas=[head_a],
        pending_head_shas=frozenset({head_a}),
        pending_runs_by_head=pending_sibling,
        checked_head_shas={head_a},
    )
    assert pending_evs == []

    # 3. Codex P1: Tests fails at 00:10 (attempt 1), passes at 00:20 (attempt 2),
    # attempt 3 starts at 00:21, while already-running Lint passes at 00:25.
    # Neither pending attempt 3 nor completed failing attempt 3 (at 00:30) may
    # allow a ci_passed closure at 00:25.
    ci_rerun_wave = [
        *ci_fail_only,
        {
            "type": "github.ci_result",
            "source": "actions",
            "run_id": 9301,
            "attempt": 2,
            "workflow": "Tests",
            "ci_event": "pull_request",
            "head_sha": head_a,
            "conclusion": "success",
            "run_started_at": "2026-11-14T00:12:00Z",
            "observed_at": "2026-11-14T00:20:00Z",
            "fingerprint": f"{RID}#3259:ci:9301:2",
        },
        {
            "type": "github.ci_result",
            "source": "actions",
            "run_id": 9304,
            "attempt": 1,
            "workflow": "Lint",
            "ci_event": "pull_request",
            "head_sha": head_a,
            "conclusion": "success",
            "created_at": "2026-11-14T00:06:00Z",
            "run_started_at": "2026-11-14T00:06:00Z",
            "observed_at": "2026-11-14T00:25:00Z",
            "fingerprint": f"{RID}#3259:ci:9304:1",
        },
    ]
    pending_att3 = {
        head_a: [
            {
                "slot": ("actions", "Tests", "pull_request"),
                "registered_at": datetime(2026, 11, 14, 0, 6, tzinfo=timezone.utc),
                "started_at": datetime(2026, 11, 14, 0, 21, tzinfo=timezone.utc),
                "attempt": 3,
                "id": 9301,
            }
        ]
    }
    evs_att3_pending, _ = ev.claim_checked_events(
        REPO,
        pr_base,
        ci_rerun_wave,
        [_checkin(1240, "2026-11-14T00:05:00Z", "All tests pass.")],
        AGENT,
        prior_claims={1240: saved_1240},
        pr_commit_shas=[head_a],
        pending_head_shas=frozenset({head_a}),
        pending_runs_by_head=pending_att3,
        checked_head_shas={head_a},
    )
    assert evs_att3_pending == []

    ci_with_att3_fail = [
        *ci_rerun_wave,
        {
            "type": "github.ci_result",
            "source": "actions",
            "run_id": 9301,
            "attempt": 3,
            "workflow": "Tests",
            "ci_event": "pull_request",
            "head_sha": head_a,
            "conclusion": "failure",
            "run_started_at": "2026-11-14T00:21:00Z",
            "observed_at": "2026-11-14T00:30:00Z",
            "fingerprint": f"{RID}#3259:ci:9301:3",
        },
    ]
    evs_att3_failed, _ = ev.claim_checked_events(
        REPO,
        pr_base,
        ci_with_att3_fail,
        [_checkin(1240, "2026-11-14T00:05:00Z", "All tests pass.")],
        AGENT,
        prior_claims={1240: saved_1240},
        pr_commit_shas=[head_a],
        checked_head_shas={head_a},
    )
    assert evs_att3_failed == []

    # 4. Codex P1: code blocks, inline code, and blockquotes in PR body edits must
    # NOT count as authored correction prose (e.g. adding an example input).
    for non_prose_html in (
        f"<p>Example input:</p><pre><code>CI failed.</code></pre><p>UNITARES agent: {AGENT}</p>",
        f"<p>Example input: <code>CI failed.</code></p><p>UNITARES agent: {AGENT}</p>",
        f"<p>Quoted log:</p><blockquote><p>CI failed.</p></blockquote><p>UNITARES agent: {AGENT}</p>",
        f"<p>Old note: <del>CI failed.</del></p><p>UNITARES agent: {AGENT}</p>",
        f"<p>Old note: <s>CI failed.</s></p><p>UNITARES agent: {AGENT}</p>",
    ):
        pr_example = dict(
            pr_base,
            updated_at="2026-11-14T00:18:00Z",
            body_html=non_prose_html,
        )
        ex_evs, _ = ev.claim_checked_events(
            REPO,
            pr_example,
            ci_fail_only,
            [_checkin(1240, "2026-11-14T00:05:00Z", "All tests pass.")],
            AGENT,
            prior_claims={1240: saved_1240},
            pr_commit_shas=[head_a],
            checked_head_shas={head_a},
        )
        assert ex_evs == []

    # 5. Codex P1: slow older rerun (run 9301 attempt 2 started 00:11, passed 00:25)
    # must NOT erase a newer sibling's failure (run 9305 started 00:12, failed 00:20).
    ci_slow_older_vs_newer_fail = [
        *ci_fail_only,
        {
            "type": "github.ci_result",
            "source": "actions",
            "run_id": 9305,
            "attempt": 1,
            "workflow": "Tests",
            "ci_event": "pull_request",
            "head_sha": head_a,
            "conclusion": "failure",
            "created_at": "2026-11-14T00:12:00Z",
            "run_started_at": "2026-11-14T00:12:00Z",
            "observed_at": "2026-11-14T00:20:00Z",
            "fingerprint": f"{RID}#3259:ci:9305:1",
        },
        {
            "type": "github.ci_result",
            "source": "actions",
            "run_id": 9301,
            "attempt": 2,
            "workflow": "Tests",
            "ci_event": "pull_request",
            "head_sha": head_a,
            "conclusion": "success",
            "run_started_at": "2026-11-14T00:11:00Z",
            "observed_at": "2026-11-14T00:25:00Z",
            "fingerprint": f"{RID}#3259:ci:9301:2",
        },
    ]
    evs_slow_older, _ = ev.claim_checked_events(
        REPO,
        pr_base,
        ci_slow_older_vs_newer_fail,
        [_checkin(1240, "2026-11-14T00:05:00Z", "All tests pass.")],
        AGENT,
        prior_claims={1240: saved_1240},
        pr_commit_shas=[head_a],
        checked_head_shas={head_a},
    )
    assert evs_slow_older == []

    # 6. Codex P1: a sibling run registered/queued at 00:15 that starts executing at
    # 00:21 and remains pending must block backdated closure at 00:20.
    pending_queued_sibling = {
        head_a: [
            {
                "slot": ("actions", "Tests", "pull_request"),
                "registered_at": datetime(2026, 11, 14, 0, 15, tzinfo=timezone.utc),
                "started_at": datetime(2026, 11, 14, 0, 21, tzinfo=timezone.utc),
                "attempt": 1,
                "id": 9306,
            }
        ]
    }
    evs_queued, _ = ev.claim_checked_events(
        REPO,
        pr_base,
        ci_with_pass,
        [_checkin(1240, "2026-11-14T00:05:00Z", "All tests pass.")],
        AGENT,
        prior_claims={1240: saved_1240},
        pr_commit_shas=[head_a],
        pending_head_shas=frozenset({head_a}),
        pending_runs_by_head=pending_queued_sibling,
        checked_head_shas={head_a},
    )
    assert evs_queued == []

    # 7. Codex P2: same-second sibling run (registered at 00:20:00 == rerun pass 00:20:00)
    # must block closure both while pending and after failing at 00:25:00.
    pending_same_sec = {
        head_a: [
            {
                "slot": ("actions", "Tests", "pull_request"),
                "registered_at": datetime(2026, 11, 14, 0, 20, tzinfo=timezone.utc),
                "started_at": datetime(2026, 11, 14, 0, 20, tzinfo=timezone.utc),
                "attempt": 1,
                "id": 9307,
            }
        ]
    }
    evs_same_sec_pending, _ = ev.claim_checked_events(
        REPO,
        pr_base,
        ci_with_pass,
        [_checkin(1240, "2026-11-14T00:05:00Z", "All tests pass.")],
        AGENT,
        prior_claims={1240: saved_1240},
        pr_commit_shas=[head_a],
        pending_head_shas=frozenset({head_a}),
        pending_runs_by_head=pending_same_sec,
        checked_head_shas={head_a},
    )
    assert evs_same_sec_pending == []

    ci_same_sec_failed = [
        *ci_with_pass,
        {
            "type": "github.ci_result",
            "source": "actions",
            "run_id": 9307,
            "attempt": 1,
            "workflow": "Tests",
            "ci_event": "pull_request",
            "head_sha": head_a,
            "conclusion": "failure",
            "created_at": "2026-11-14T00:20:00Z",
            "run_started_at": "2026-11-14T00:20:00Z",
            "observed_at": "2026-11-14T00:25:00Z",
            "fingerprint": f"{RID}#3259:ci:9307:1",
        },
    ]
    evs_same_sec_failed, _ = ev.claim_checked_events(
        REPO,
        pr_base,
        ci_same_sec_failed,
        [_checkin(1240, "2026-11-14T00:05:00Z", "All tests pass.")],
        AGENT,
        prior_claims={1240: saved_1240},
        pr_commit_shas=[head_a],
        checked_head_shas={head_a},
    )
    assert evs_same_sec_failed == []


def test_same_name_different_workflow_ids_and_stale_external_check_block_closure(pr_open):
    """Codex P1 & P2:
    1. Two distinct Actions workflows sharing display name 'CI' on 'pull_request'
       must stay in separate closure slots keyed by workflow_id.
    2. A completed external check with conclusion 'stale' must block ci_passed closure."""
    head_a = "262a42ab60980bbfcb40f6edc2d84bc3fa8662d4"
    pr1 = dict(pr_open, number=3259, head={"sha": head_a, "ref": "feat/wf-id-stale"})

    class TwoWorkflowSameNameReader(FakeReader):
        def __init__(self, *, include_stale_check: bool = False, pass_wf_101: bool = False):
            super().__init__(pulls=[pr1])
            self._include_stale = include_stale_check
            self._pass_wf_101 = pass_wf_101

        def timeline(self, repo, number):
            return []

        def commit_shas(self, repo, number):
            return [head_a]

        def workflow_runs(self, repo, branch):
            base_run = next(r for r in super().workflow_runs(repo, branch) if r["name"] == "Tests")
            runs_out = [
                dict(
                    base_run,
                    id=9501,
                    workflow_id=101,
                    name="CI",
                    event="pull_request",
                    head_sha=head_a,
                    head_branch="feat/wf-id-stale",
                    status="completed",
                    conclusion="success" if self._pass_wf_101 else "failure",
                    run_attempt=2 if self._pass_wf_101 else 1,
                    created_at="2026-11-14T00:06:00Z",
                    run_started_at="2026-11-14T00:18:00Z" if self._pass_wf_101 else "2026-11-14T00:07:00Z",
                    updated_at="2026-11-14T00:25:00Z" if self._pass_wf_101 else "2026-11-14T00:10:00Z",
                    pull_requests=[{"number": 3259}],
                ),
                dict(
                    base_run,
                    id=9502,
                    workflow_id=202,
                    name="CI",
                    event="pull_request",
                    head_sha=head_a,
                    head_branch="feat/wf-id-stale",
                    status="completed",
                    conclusion="success",
                    run_attempt=1,
                    created_at="2026-11-14T00:06:00Z",
                    run_started_at="2026-11-14T00:07:00Z",
                    updated_at="2026-11-14T00:20:00Z",
                    pull_requests=[{"number": 3259}],
                ),
            ]
            return runs_out

        def run_attempt(self, repo, run_id, attempt):
            assert (run_id, attempt) == (9501, 1)
            base_run = next(r for r in super().workflow_runs(repo, "feat/wf-id-stale") if r["name"] == "Tests")
            return dict(
                base_run,
                id=9501,
                workflow_id=101,
                name="CI",
                event="pull_request",
                head_sha=head_a,
                head_branch="feat/wf-id-stale",
                status="completed",
                conclusion="failure",
                run_attempt=1,
                created_at="2026-11-14T00:06:00Z",
                run_started_at="2026-11-14T00:07:00Z",
                updated_at="2026-11-14T00:10:00Z",
                pull_requests=[{"number": 3259}],
            )

        def check_runs(self, repo, sha):
            if not self._include_stale:
                return []
            return [
                {
                    "id": 9601,
                    "name": "External-Lint",
                    "app": {"slug": "external-ci"},
                    "head_sha": head_a,
                    "status": "completed",
                    "conclusion": "stale",
                    "started_at": "2026-11-14T00:06:00Z",
                    "completed_at": "2026-11-14T00:12:00Z",
                }
            ]

    # 1. P1: workflow 101 fails at 00:10 while distinct workflow 202 (also named "CI")
    # passes at 00:20 -> claim MUST stay open!
    out_same_name = io.StringIO()
    obs.run_cycle(
        TwoWorkflowSameNameReader(include_stale_check=False, pass_wf_101=False),
        [REPO],
        obs.DryRunWriter(out_same_name),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {AGENT: [_checkin(1250, "2026-11-14T00:05:00Z", "All tests pass.")]}
        ),
    )
    claims_1 = [
        json.loads(line)
        for line in out_same_name.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [(c["checkin_state_id"], c["status"], c["closed_by"]) for c in claims_1] == [
        (1250, "open", None),
    ]

    # 2. P2: workflow 101 now passes at 00:25 too, but an external check concluded "stale"
    # at 00:12 -> claim MUST stay open!
    out_stale = io.StringIO()
    obs.run_cycle(
        TwoWorkflowSameNameReader(include_stale_check=True, pass_wf_101=True),
        [REPO],
        obs.DryRunWriter(out_stale),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {AGENT: [_checkin(1251, "2026-11-14T00:05:00Z", "All tests pass.")]}
        ),
    )
    claims_2 = [
        json.loads(line)
        for line in out_stale.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [(c["checkin_state_id"], c["status"], c["closed_by"]) for c in claims_2] == [
        (1251, "open", None),
    ]

    # 3. Without the stale check and with BOTH workflow 101 and workflow 202 passing, closes cleanly.
    out_ok = io.StringIO()
    obs.run_cycle(
        TwoWorkflowSameNameReader(include_stale_check=False, pass_wf_101=True),
        [REPO],
        obs.DryRunWriter(out_ok),
        seen=lambda fp: False,
        mark=lambda fp, t: None,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=_StaticTimelineReader(
            {AGENT: [_checkin(1252, "2026-11-14T00:05:00Z", "All tests pass.")]}
        ),
    )
    claims_3 = [
        json.loads(line)
        for line in out_ok.getvalue().splitlines()
        if json.loads(line)["type"] == "github.claim_checked"
    ]
    assert [(c["checkin_state_id"], c["status"], c["closed_by"]) for c in claims_3] == [
        (1252, "open", None),
        (1252, "closed", "ci_passed"),
    ]

    # Codex P1: a stale head A's rerun passing at 00:30 AFTER newer head B started/failed
    # at 00:20 must NOT close the claim while head B remains red.
    head_b = HEAD
    pr_ab = dict(pr_open, number=3259, head={"sha": head_b, "ref": "feat/stale-head-rerun"})
    ci_ab = [
        {
            "type": "github.ci_result",
            "source": "actions",
            "run_id": 9701,
            "attempt": 1,
            "workflow": "Tests",
            "ci_event": "pull_request",
            "head_sha": head_a,
            "conclusion": "failure",
            "observed_at": "2026-11-14T00:10:00Z",
            "fingerprint": f"{RID}#3259:ci:9701:1",
        },
        {
            "type": "github.ci_result",
            "source": "actions",
            "run_id": 9702,
            "attempt": 1,
            "workflow": "Tests",
            "ci_event": "pull_request",
            "head_sha": head_b,
            "conclusion": "failure",
            "observed_at": "2026-11-14T00:20:00Z",
            "fingerprint": f"{RID}#3259:ci:9702:1",
        },
        {
            "type": "github.ci_result",
            "source": "actions",
            "run_id": 9701,
            "attempt": 2,
            "workflow": "Tests",
            "ci_event": "pull_request",
            "head_sha": head_a,
            "conclusion": "success",
            "run_started_at": "2026-11-14T00:22:00Z",
            "observed_at": "2026-11-14T00:30:00Z",
            "fingerprint": f"{RID}#3259:ci:9701:2",
        },
    ]
    evs_stale_head, _ = ev.claim_checked_events(
        REPO,
        pr_ab,
        ci_ab,
        [_checkin(1253, "2026-11-14T00:05:00Z", "All tests pass.")],
        AGENT,
        pr_commit_shas=[head_a, head_b],
        checked_head_shas={head_a, head_b},
    )
    assert [(e["checkin_state_id"], e["status"], e["closed_by"]) for e in evs_stale_head] == [
        (1253, "open", None),
    ]

    # Codex P1: a later independent run registered at 00:40 and failing at 00:50 must NOT
    # be grouped into the initial wave that already passed at 00:10.
    ci_later_separate_run = [
        {
            "type": "github.ci_result",
            "source": "actions",
            "run_id": 9801,
            "attempt": 1,
            "workflow": "Tests",
            "ci_event": "pull_request",
            "head_sha": head_a,
            "conclusion": "success",
            "created_at": "2026-11-14T00:06:00Z",
            "run_started_at": "2026-11-14T00:06:00Z",
            "observed_at": "2026-11-14T00:10:00Z",
            "fingerprint": f"{RID}#3259:ci:9801:1",
        },
        {
            "type": "github.ci_result",
            "source": "actions",
            "run_id": 9802,
            "attempt": 1,
            "workflow": "Tests",
            "ci_event": "pull_request",
            "head_sha": head_a,
            "conclusion": "failure",
            "created_at": "2026-11-14T00:40:00Z",
            "run_started_at": "2026-11-14T00:40:00Z",
            "observed_at": "2026-11-14T00:50:00Z",
            "fingerprint": f"{RID}#3259:ci:9802:1",
        },
    ]
    pr_wave = dict(pr_open, number=3259, head={"sha": head_a, "ref": "feat/wave-boundary"})
    evs_wave, _ = ev.claim_checked_events(
        REPO,
        pr_wave,
        ci_later_separate_run,
        [_checkin(1254, "2026-11-14T00:05:00Z", "All tests pass.")],
        AGENT,
        pr_commit_shas=[head_a],
        checked_head_shas={head_a},
    )
    assert evs_wave == []

    # Codex P2: renaming a workflow's display name ("Tests" -> "Unit tests") while keeping
    # the same workflow_id=101 must still match the saved failing slot and close on pass.
    ci_renamed_wf = [
        {
            "type": "github.ci_result",
            "source": "actions",
            "run_id": 9901,
            "workflow_id": 101,
            "attempt": 1,
            "workflow": "Tests",
            "ci_event": "pull_request",
            "head_sha": head_a,
            "conclusion": "failure",
            "observed_at": "2026-11-14T00:10:00Z",
            "fingerprint": f"{RID}#3259:ci:9901:1",
        },
        {
            "type": "github.ci_result",
            "source": "actions",
            "run_id": 9902,
            "workflow_id": 101,
            "attempt": 1,
            "workflow": "Unit tests",
            "ci_event": "pull_request",
            "head_sha": head_b,
            "conclusion": "success",
            "observed_at": "2026-11-14T00:20:00Z",
            "fingerprint": f"{RID}#3259:ci:9902:1",
        },
    ]
    evs_renamed, _ = ev.claim_checked_events(
        REPO,
        pr_ab,
        ci_renamed_wf,
        [_checkin(1255, "2026-11-14T00:05:00Z", "All tests pass.")],
        AGENT,
        pr_commit_shas=[head_a, head_b],
        checked_head_shas={head_a, head_b},
    )
    assert [(e["checkin_state_id"], e["status"], e["closed_by"]) for e in evs_renamed] == [
        (1255, "open", None),
        (1255, "closed", "ci_passed"),
    ]

    # Codex P2: every failing workflow in the opening wave (Unit + Integration) must
    # actually succeed on head B; skipping or omitting Integration must NOT close.
    ci_two_fails_one_skipped = [
        {
            "type": "github.ci_result",
            "source": "actions",
            "run_id": 9911,
            "workflow_id": 301,
            "attempt": 1,
            "workflow": "Unit",
            "ci_event": "pull_request",
            "head_sha": head_a,
            "conclusion": "failure",
            "created_at": "2026-11-14T00:06:00Z",
            "observed_at": "2026-11-14T00:10:00Z",
            "fingerprint": f"{RID}#3259:ci:9911:1",
        },
        {
            "type": "github.ci_result",
            "source": "actions",
            "run_id": 9912,
            "workflow_id": 302,
            "attempt": 1,
            "workflow": "Integration",
            "ci_event": "pull_request",
            "head_sha": head_a,
            "conclusion": "failure",
            "created_at": "2026-11-14T00:06:00Z",
            "observed_at": "2026-11-14T00:12:00Z",
            "fingerprint": f"{RID}#3259:ci:9912:1",
        },
        {
            "type": "github.ci_result",
            "source": "actions",
            "run_id": 9913,
            "workflow_id": 301,
            "attempt": 1,
            "workflow": "Unit",
            "ci_event": "pull_request",
            "head_sha": head_b,
            "conclusion": "success",
            "created_at": "2026-11-14T00:16:00Z",
            "observed_at": "2026-11-14T00:20:00Z",
            "fingerprint": f"{RID}#3259:ci:9913:1",
        },
        {
            "type": "github.ci_result",
            "source": "actions",
            "run_id": 9914,
            "workflow_id": 302,
            "attempt": 1,
            "workflow": "Integration",
            "ci_event": "pull_request",
            "head_sha": head_b,
            "conclusion": "skipped",
            "created_at": "2026-11-14T00:16:00Z",
            "observed_at": "2026-11-14T00:20:00Z",
            "fingerprint": f"{RID}#3259:ci:9914:1",
        },
    ]
    evs_multi_fail_skip, _ = ev.claim_checked_events(
        REPO,
        pr_ab,
        ci_two_fails_one_skipped,
        [_checkin(1256, "2026-11-14T00:05:00Z", "All tests pass.")],
        AGENT,
        pr_commit_shas=[head_a, head_b],
        checked_head_shas={head_a, head_b},
    )
    assert [(e["checkin_state_id"], e["status"], e["closed_by"]) for e in evs_multi_fail_skip] == [
        (1256, "open", None),
    ]

    # Codex P1: two-poll variant — Poll 1 sees Unit fail while Integration is still
    # pending (persisting only Unit); Poll 2 sees Integration finish failing on head A
    # and head B pass Unit while Integration is skipped -> must NOT close!
    evs_poll1, recs_poll1 = ev.claim_checked_events(
        REPO,
        pr_ab,
        [ci_two_fails_one_skipped[0]],
        [_checkin(1257, "2026-11-14T00:05:00Z", "All tests pass.")],
        AGENT,
        pr_commit_shas=[head_a],
        pending_head_shas=frozenset({head_a}),
        pending_runs_by_head={
            head_a: [
                {
                    "slot": ("actions", "id:302", "pull_request"),
                    "registered_at": datetime(2026, 11, 14, 0, 6, tzinfo=timezone.utc),
                    "started_at": datetime(2026, 11, 14, 0, 6, tzinfo=timezone.utc),
                    "attempt": 1,
                    "id": 9912,
                }
            ]
        },
        checked_head_shas={head_a},
    )
    assert [(e["checkin_state_id"], e["status"]) for e in evs_poll1] == [(1257, "open")]
    saved_1257 = next(iter(recs_poll1.values()))
    assert saved_1257["failing_slots"] == [["actions", "id:301", "pull_request"]]

    evs_poll2, recs_poll2 = ev.claim_checked_events(
        REPO,
        pr_ab,
        ci_two_fails_one_skipped,
        [_checkin(1257, "2026-11-14T00:05:00Z", "All tests pass.")],
        AGENT,
        prior_claims={1257: saved_1257},
        pr_commit_shas=[head_a, head_b],
        checked_head_shas={head_a, head_b},
    )
    assert evs_poll2 == []
    refreshed_1257 = next(iter(recs_poll2.values()))
    assert ["actions", "id:302", "pull_request"] in refreshed_1257["failing_slots"]

    # Codex P2: quoted/backticked examples in check-in excerpts must neither open nor close claims.
    for quoted_example in (
        "Added a fixture containing `CI failed.`.",
        'Added a fixture containing "CI failed.".',
        "Added a fixture containing `All tests pass.`.",
        'Documented "All tests pass." in examples.',
    ):
        assert ev.is_claim_correction(quoted_example) is False
        assert ev.is_success_claim(quoted_example) is False

    # Codex P1: overlapping downstream failure completing before a slower initial
    # sibling extends wave_end must still be included in the opening wave, while a
    # later independent failure (even overlapping a sequential rerun of an earlier
    # slot) remains outside the opening wave.
    ci_overlapping_wave = [
        {
            "type": "github.ci_result",
            "source": "actions",
            "run_id": 9921,
            "workflow_id": 401,
            "attempt": 1,
            "workflow": "FastCheck",
            "ci_event": "pull_request",
            "head_sha": head_a,
            "conclusion": "success",
            "created_at": "2026-11-14T00:01:00Z",
            "observed_at": "2026-11-14T00:10:00Z",
            "fingerprint": f"{RID}#3259:ci:9921:1",
        },
        {
            "type": "github.ci_result",
            "source": "actions",
            "run_id": 9922,
            "workflow_id": 402,
            "attempt": 1,
            "workflow": "DownstreamFail",
            "ci_event": "workflow_run",
            "head_sha": head_a,
            "conclusion": "failure",
            "created_at": "2026-11-14T00:11:00Z",
            "observed_at": "2026-11-14T00:12:00Z",
            "fingerprint": f"{RID}#3259:ci:9922:1",
        },
        {
            "type": "github.ci_result",
            "source": "actions",
            "run_id": 9923,
            "workflow_id": 403,
            "attempt": 1,
            "workflow": "SlowCheck",
            "ci_event": "pull_request",
            "head_sha": head_a,
            "conclusion": "success",
            "created_at": "2026-11-14T00:01:00Z",
            "observed_at": "2026-11-14T00:20:00Z",
            "fingerprint": f"{RID}#3259:ci:9923:1",
        },
    ]
    settled_wave: set[str] = set()
    evs_wave, _ = ev.claim_checked_events(
        REPO,
        pr_ab,
        ci_overlapping_wave,
        [_checkin(1258, "2026-11-14T00:05:00Z", "All tests pass.")],
        AGENT,
        pr_commit_shas=[head_a],
        checked_head_shas={head_a},
        now=datetime(2026, 11, 14, 1, 0, tzinfo=timezone.utc),
        settled_claim_keys=settled_wave,
    )
    assert [(e["checkin_state_id"], e["status"], e["workflow"]) for e in evs_wave] == [
        (1258, "open", "DownstreamFail"),
    ]
    assert not settled_wave

    # Sequential rerun of FastCheck (attempt 2, 00:15..00:30) must NOT bridge a
    # later independent failure (00:25..00:26) into the opening wave when the
    # opening wave itself passed cleanly.
    ci_rerun_no_bridge = [
        ci_overlapping_wave[0],
        ci_overlapping_wave[2],
        {
            "type": "github.ci_result",
            "source": "actions",
            "run_id": 9921,
            "workflow_id": 401,
            "attempt": 2,
            "workflow": "FastCheck",
            "ci_event": "pull_request",
            "head_sha": head_a,
            "conclusion": "success",
            "created_at": "2026-11-14T00:01:00Z",
            "run_started_at": "2026-11-14T00:15:00Z",
            "observed_at": "2026-11-14T00:30:00Z",
            "fingerprint": f"{RID}#3259:ci:9921:2",
        },
        {
            "type": "github.ci_result",
            "source": "actions",
            "run_id": 9924,
            "workflow_id": 404,
            "attempt": 1,
            "workflow": "LateIndependent",
            "ci_event": "workflow_dispatch",
            "head_sha": head_a,
            "conclusion": "failure",
            "created_at": "2026-11-14T00:25:00Z",
            "observed_at": "2026-11-14T00:26:00Z",
            "fingerprint": f"{RID}#3259:ci:9924:1",
        },
    ]
    evs_no_bridge, _ = ev.claim_checked_events(
        REPO,
        pr_ab,
        ci_rerun_no_bridge,
        [_checkin(1259, "2026-11-14T00:05:00Z", "All tests pass.")],
        AGENT,
        pr_commit_shas=[head_a],
        checked_head_shas={head_a},
    )
    assert evs_no_bridge == []

    # Codex P1: do not close via ci_passed on head B while an opening-wave run on
    # head A (Integration) is still pending — otherwise Integration failing later on
    # head A would be lost after permanent premature closure.
    ci_head_a_unit_fail_head_b_unit_pass = [
        ci_two_fails_one_skipped[0],  # head A Unit fails 00:10 (created 00:06)
        ci_two_fails_one_skipped[2],  # head B Unit passes 00:20 (created 00:16)
    ]
    evs_wait_open_wave, recs_wait_open_wave = ev.claim_checked_events(
        REPO,
        pr_ab,
        ci_head_a_unit_fail_head_b_unit_pass,
        [_checkin(1260, "2026-11-14T00:05:00Z", "All tests pass.")],
        AGENT,
        pr_commit_shas=[head_a, head_b],
        pending_head_shas=frozenset({head_a}),
        pending_runs_by_head={
            head_a: [
                {
                    "slot": ("actions", "id:302", "pull_request"),
                    "registered_at": datetime(2026, 11, 14, 0, 6, tzinfo=timezone.utc),
                    "started_at": datetime(2026, 11, 14, 0, 6, tzinfo=timezone.utc),
                    "attempt": 1,
                    "id": 9912,
                }
            ]
        },
        checked_head_shas={head_a, head_b},
    )
    assert [(e["checkin_state_id"], e["status"], e["closed_by"]) for e in evs_wait_open_wave] == [
        (1260, "open", None),
    ]
    saved_1260 = next(iter(recs_wait_open_wave.values()))

    # Saved claim still defers ci_passed while head A Integration remains pending
    # (both with pending_runs_by_head and with head-only pending_head_shas fallback).
    evs_wait_saved, _ = ev.claim_checked_events(
        REPO,
        pr_ab,
        ci_head_a_unit_fail_head_b_unit_pass,
        [_checkin(1260, "2026-11-14T00:05:00Z", "All tests pass.")],
        AGENT,
        prior_claims={1260: saved_1260},
        pr_commit_shas=[head_a, head_b],
        pending_head_shas=frozenset({head_a}),
        pending_runs_by_head={
            head_a: [
                {
                    "slot": ("actions", "id:302", "pull_request"),
                    "registered_at": datetime(2026, 11, 14, 0, 6, tzinfo=timezone.utc),
                    "started_at": datetime(2026, 11, 14, 0, 6, tzinfo=timezone.utc),
                    "attempt": 1,
                    "id": 9912,
                }
            ]
        },
        checked_head_shas={head_a, head_b},
    )
    assert evs_wait_saved == []

    evs_head_only_new, recs_head_only = ev.claim_checked_events(
        REPO,
        pr_ab,
        ci_head_a_unit_fail_head_b_unit_pass,
        [_checkin(1262, "2026-11-14T00:05:00Z", "All tests pass.")],
        AGENT,
        pr_commit_shas=[head_a, head_b],
        pending_head_shas=frozenset({head_a}),
        checked_head_shas={head_a, head_b},
    )
    assert [(e["checkin_state_id"], e["status"], e["closed_by"]) for e in evs_head_only_new] == [
        (1262, "open", None),
    ]
    saved_1262 = next(iter(recs_head_only.values()))
    evs_head_only_saved, _ = ev.claim_checked_events(
        REPO,
        pr_ab,
        ci_head_a_unit_fail_head_b_unit_pass,
        [_checkin(1262, "2026-11-14T00:05:00Z", "All tests pass.")],
        AGENT,
        prior_claims={1262: saved_1262},
        pr_commit_shas=[head_a, head_b],
        pending_head_shas=frozenset({head_a}),
        checked_head_shas={head_a, head_b},
    )
    assert evs_head_only_saved == []

    # Separate agent_checkin correction and pr_body_edit closure still succeed while
    # head A's opening wave is pending.
    evs_checkin_while_pending, _ = ev.claim_checked_events(
        REPO,
        pr_ab,
        ci_head_a_unit_fail_head_b_unit_pass,
        [
            _checkin(1260, "2026-11-14T00:05:00Z", "All tests pass."),
            _checkin(1263, "2026-11-14T00:15:00Z", "Tests failed on CI, fixing now."),
        ],
        AGENT,
        prior_claims={1260: saved_1260},
        pr_commit_shas=[head_a, head_b],
        pending_head_shas=frozenset({head_a}),
        checked_head_shas={head_a, head_b},
    )
    assert [
        (e["checkin_state_id"], e["status"], e["closed_by"]) for e in evs_checkin_while_pending
    ] == [(1260, "closed", "agent_checkin")]

    pr_ab_corrected_body = dict(
        pr_ab,
        body_html="<p>CI tests failed; investigating fix.</p>",
        updated_at="2026-11-14T00:16:00Z",
    )
    evs_body_while_pending, _ = ev.claim_checked_events(
        REPO,
        pr_ab_corrected_body,
        ci_head_a_unit_fail_head_b_unit_pass,
        [_checkin(1260, "2026-11-14T00:05:00Z", "All tests pass.")],
        AGENT,
        prior_claims={1260: saved_1260},
        pr_commit_shas=[head_a, head_b],
        pending_head_shas=frozenset({head_a}),
        checked_head_shas={head_a, head_b},
    )
    assert [
        (e["checkin_state_id"], e["status"], e["closed_by"]) for e in evs_body_while_pending
    ] == [(1260, "closed", "pr_body_edit")]

    # Pending-to-failure transition: once head A Integration fails at 00:25, head B
    # (which never ran Integration) must leave the claim open and persist Integration
    # in failing_slots.
    ci_head_a_integ_fail = [
        ci_two_fails_one_skipped[0],
        dict(ci_two_fails_one_skipped[1], conclusion="failure", observed_at="2026-11-14T00:25:00Z"),
        ci_two_fails_one_skipped[2],
    ]
    evs_after_open_wave_fail, recs_after_open_wave_fail = ev.claim_checked_events(
        REPO,
        pr_ab,
        ci_head_a_integ_fail,
        [_checkin(1260, "2026-11-14T00:05:00Z", "All tests pass.")],
        AGENT,
        prior_claims={1260: saved_1260},
        pr_commit_shas=[head_a, head_b],
        checked_head_shas={head_a, head_b},
    )
    assert evs_after_open_wave_fail == []
    assert ["actions", "id:302", "pull_request"] in next(
        iter(recs_after_open_wave_fail.values())
    )["failing_slots"]

    # Pending-to-pass transition: once head A's Integration finishes passing (no longer
    # pending), head B passing Unit is sufficient to close the claim.
    ci_head_a_integ_pass = [
        ci_two_fails_one_skipped[0],
        dict(ci_two_fails_one_skipped[1], conclusion="success", observed_at="2026-11-14T00:25:00Z"),
        ci_two_fails_one_skipped[2],
    ]
    evs_after_open_wave_pass, _ = ev.claim_checked_events(
        REPO,
        pr_ab,
        ci_head_a_integ_pass,
        [_checkin(1260, "2026-11-14T00:05:00Z", "All tests pass.")],
        AGENT,
        prior_claims={1260: saved_1260},
        pr_commit_shas=[head_a, head_b],
        checked_head_shas={head_a, head_b},
    )
    assert [(e["checkin_state_id"], e["status"], e["closed_by"]) for e in evs_after_open_wave_pass] == [
        (1260, "closed", "ci_passed"),
    ]

    # Conversely, a pending sequential rerun (attempt 2) of head A's already-failed
    # Unit workflow OR a provably later unrelated pending run (00:25 > wave_end 00:10)
    # must NOT block head B from closing once head B passes Unit.
    evs_rerun_no_block, _ = ev.claim_checked_events(
        REPO,
        pr_ab,
        ci_head_a_unit_fail_head_b_unit_pass,
        [_checkin(1261, "2026-11-14T00:05:00Z", "All tests pass.")],
        AGENT,
        pr_commit_shas=[head_a, head_b],
        pending_head_shas=frozenset({head_a}),
        pending_runs_by_head={
            head_a: [
                {
                    "slot": ("actions", "id:301", "pull_request"),
                    "registered_at": datetime(2026, 11, 14, 0, 6, tzinfo=timezone.utc),
                    "started_at": datetime(2026, 11, 14, 0, 12, tzinfo=timezone.utc),
                    "attempt": 2,
                    "id": 9911,
                },
                {
                    "slot": ("actions", "id:404", "workflow_dispatch"),
                    "registered_at": datetime(2026, 11, 14, 0, 25, tzinfo=timezone.utc),
                    "started_at": datetime(2026, 11, 14, 0, 25, tzinfo=timezone.utc),
                    "attempt": 1,
                    "id": 9925,
                },
            ]
        },
        checked_head_shas={head_a, head_b},
    )
    assert [(e["checkin_state_id"], e["status"], e["closed_by"]) for e in evs_rerun_no_block] == [
        (1261, "open", None),
        (1261, "closed", "ci_passed"),
    ]


def test_queued_external_replacement_check_markdown_blockquotes_and_joint_list_parser(
    tmp_path, pr_open
):
    head_a = "262a42ab60980bbfcb40f6edc2d84bc3fa8662d4"
    pr_a = dict(pr_open, number=3259, head={"sha": head_a, "ref": "feat/ext-queued"})

    # 1. CodeQL fix: bounded non-regex joint-list separator parser preserves
    # supported PR-reference lists and rejects unrelated clauses / huge padding.
    for valid_sep in (",", ", ", ", and ", " and ", " AND ", " & ", "&", " / ", "/", ",\n    and "):
        assert ev._is_joint_list_separator(valid_sep) is True
    for bad_sep in ("", " ", "and", ", and", " tests pass, "):
        assert ev._is_joint_list_separator(bad_sep) is False

    peers = [
        {"repo": REPO, "pr": 3259, "head_ref": "feat/ext-queued"},
        {"repo": REPO, "pr": 3260, "head_ref": "feat/other"},
    ]
    assert (
        ev.scoped_excerpt_for_pr(
            "PR #3259, and PR #3260 all tests pass.",
            REPO,
            3259,
            "feat/ext-queued",
            agent_prs=peers,
            other_agent_prs={3260},
        )
        == "PR #3259, and PR #3260 all tests pass"
    )
    assert (
        ev.scoped_excerpt_for_pr(
            "PR #3259 tests pass, PR #3260 updated docs.",
            REPO,
            3259,
            "feat/ext-queued",
            agent_prs=peers,
            other_agent_prs={3260},
        )
        == ""
    )

    # 2. Codex P2 / P1: Markdown blockquotes must not open or close claims — both
    # in raw multiline strings AND after production ``make_report_excerpt()``
    # whitespace collapsing — without guessing where a flattened quote ends,
    # while preserving ordinary claims, corrections, raw multiline follow-ons,
    # preceding unquoted text, and numeric '>' comparisons.
    from src.report_excerpt import make_report_excerpt

    raw_quote_pos = "Documented the example:\n> All tests pass."
    raw_quote_neg = "Documented the example:\n> CI failed."
    raw_unpunct_pos = "Documented the example\n> All tests pass."
    raw_unpunct_neg = "Documented the example\n> CI failed."
    raw_follow_pos = "> CI failed.\nAll tests pass."
    raw_follow_neg = "> All tests pass.\nCI failed on integration."
    raw_quote_multi_sent = "Documented the example:\n> First sentence. All tests pass."
    raw_quote_semi = "Documented the example:\n> All tests pass; CI failed."
    flat_quote_pos = make_report_excerpt(raw_quote_pos)
    flat_quote_neg = make_report_excerpt(raw_quote_neg)
    flat_unpunct_pos = make_report_excerpt(raw_unpunct_pos)
    flat_unpunct_neg = make_report_excerpt(raw_unpunct_neg)
    flat_follow_pos = make_report_excerpt(raw_follow_pos)
    flat_quote_multi_sent = make_report_excerpt(raw_quote_multi_sent)
    flat_quote_semi = make_report_excerpt(raw_quote_semi)
    flat_ordinary_claim = make_report_excerpt("All tests pass.")
    flat_ordinary_corr = make_report_excerpt("CI failed on integration.")
    flat_preceding_claim = make_report_excerpt("All tests pass.\n> CI failed.")
    assert flat_quote_pos == "Documented the example: > All tests pass."
    assert flat_quote_neg == "Documented the example: > CI failed."
    assert flat_unpunct_pos == "Documented the example > All tests pass."
    assert flat_unpunct_neg == "Documented the example > CI failed."

    for ex_pos in (
        raw_quote_pos,
        flat_quote_pos,
        raw_unpunct_pos,
        flat_unpunct_pos,
        flat_quote_multi_sent,
        flat_follow_pos,
        raw_quote_semi,
        flat_quote_semi,
    ):
        assert ev.is_success_claim(ex_pos) is False
    for ex_neg in (
        raw_quote_neg,
        flat_quote_neg,
        raw_unpunct_neg,
        flat_unpunct_neg,
        raw_quote_semi,
        flat_quote_semi,
    ):
        assert ev.is_claim_correction(ex_neg) is False
    assert ev.is_success_claim(raw_follow_pos) is True
    assert ev.is_claim_correction(raw_follow_neg) is True
    assert ev.is_success_claim(raw_follow_neg) is False
    assert ev.is_success_claim(flat_ordinary_claim) is True
    assert ev.is_claim_correction(flat_ordinary_corr) is True
    assert ev.is_success_claim(flat_preceding_claim) is True
    assert ev.is_claim_correction(flat_preceding_claim) is False
    assert ev.is_success_claim(make_report_excerpt("Coverage > 90% and all tests pass.")) is True
    assert ev.is_success_claim(make_report_excerpt("Coverage: > 90% and all tests pass.")) is True
    assert ev.is_success_claim(make_report_excerpt("Coverage: >= 90% and all tests pass.")) is True
    assert ev.is_success_claim(make_report_excerpt("Latency > -5ms and all tests pass.")) is True
    assert ev.is_success_claim(make_report_excerpt("a -> b; all tests pass.")) is True

    wf_fail_only = [
        {
            "id": 9951,
            "workflow_id": 501,
            "name": "Tests",
            "event": "pull_request",
            "head_sha": head_a,
            "run_attempt": 1,
            "status": "completed",
            "conclusion": "failure",
            "created_at": "2026-11-14T00:01:00Z",
            "run_started_at": "2026-11-14T00:01:00Z",
            "updated_at": "2026-11-14T00:10:00Z",
        }
    ]
    ci_fail_only = ev.ci_events(REPO, pr_a, wf_fail_only, [], AGENT, pr_commit_shas=[head_a])
    evs_quote_open, _ = ev.claim_checked_events(
        REPO,
        pr_a,
        ci_fail_only,
        [
            _checkin(1270, "2026-11-14T00:05:00Z", raw_quote_pos),
            _checkin(1274, "2026-11-14T00:06:00Z", flat_quote_pos),
            _checkin(1276, "2026-11-14T00:07:00Z", flat_quote_multi_sent),
            _checkin(1279, "2026-11-14T00:08:00Z", flat_unpunct_pos),
        ],
        AGENT,
        pr_commit_shas=[head_a],
        checked_head_shas={head_a},
        run_events_by_id={9951: "pull_request"},
        run_workflow_ids_by_id={9951: 501},
    )
    assert evs_quote_open == []

    evs_unquoted_follow, recs_unquoted_follow = ev.claim_checked_events(
        REPO,
        pr_a,
        ci_fail_only,
        [_checkin(1271, "2026-11-14T00:05:00Z", raw_follow_pos)],
        AGENT,
        pr_commit_shas=[head_a],
        checked_head_shas={head_a},
        run_events_by_id={9951: "pull_request"},
        run_workflow_ids_by_id={9951: 501},
    )
    assert [(e["checkin_state_id"], e["status"]) for e in evs_unquoted_follow] == [(1271, "open")]
    saved_1271 = json.loads(json.dumps(next(iter(recs_unquoted_follow.values()))))

    evs_quote_close, _ = ev.claim_checked_events(
        REPO,
        pr_a,
        ci_fail_only,
        [
            _checkin(1271, "2026-11-14T00:05:00Z", raw_follow_pos),
            _checkin(1272, "2026-11-14T00:12:00Z", raw_quote_neg),
            _checkin(1275, "2026-11-14T00:13:00Z", flat_quote_neg),
            _checkin(1288, "2026-11-14T00:14:00Z", flat_unpunct_neg),
        ],
        AGENT,
        prior_claims={1271: saved_1271},
        pr_commit_shas=[head_a],
        checked_head_shas={head_a},
        run_events_by_id={9951: "pull_request"},
        run_workflow_ids_by_id={9951: 501},
    )
    assert evs_quote_close == []

    evs_follow_close, _ = ev.claim_checked_events(
        REPO,
        pr_a,
        ci_fail_only,
        [
            _checkin(1271, "2026-11-14T00:05:00Z", raw_follow_pos),
            _checkin(1273, "2026-11-14T00:12:00Z", raw_follow_neg),
        ],
        AGENT,
        prior_claims={1271: saved_1271},
        pr_commit_shas=[head_a],
        checked_head_shas={head_a},
        run_events_by_id={9951: "pull_request"},
        run_workflow_ids_by_id={9951: 501},
    )
    assert [(e["checkin_state_id"], e["status"], e["closed_by"]) for e in evs_follow_close] == [
        (1271, "closed", "agent_checkin"),
    ]

    evs_flat_ordinary_open, recs_flat_ordinary = ev.claim_checked_events(
        REPO,
        pr_a,
        ci_fail_only,
        [_checkin(1277, "2026-11-14T00:05:00Z", flat_ordinary_claim)],
        AGENT,
        pr_commit_shas=[head_a],
        checked_head_shas={head_a},
        run_events_by_id={9951: "pull_request"},
        run_workflow_ids_by_id={9951: 501},
    )
    assert [(e["checkin_state_id"], e["status"]) for e in evs_flat_ordinary_open] == [(1277, "open")]
    saved_1277 = json.loads(json.dumps(next(iter(recs_flat_ordinary.values()))))
    evs_flat_ordinary_close, _ = ev.claim_checked_events(
        REPO,
        pr_a,
        ci_fail_only,
        [
            _checkin(1277, "2026-11-14T00:05:00Z", flat_ordinary_claim),
            _checkin(1278, "2026-11-14T00:12:00Z", flat_ordinary_corr),
        ],
        AGENT,
        prior_claims={1277: saved_1277},
        pr_commit_shas=[head_a],
        checked_head_shas={head_a},
        run_events_by_id={9951: "pull_request"},
        run_workflow_ids_by_id={9951: 501},
    )
    assert [(e["checkin_state_id"], e["status"], e["closed_by"]) for e in evs_flat_ordinary_close] == [
        (1277, "closed", "agent_checkin"),
    ]

    # 3. Codex P1: queued replacement external check followed by completion across polls.
    wf_fail_and_pass = [
        wf_fail_only[0],
        {
            "id": 9951,
            "workflow_id": 501,
            "name": "Tests",
            "event": "pull_request",
            "head_sha": head_a,
            "run_attempt": 2,
            "status": "completed",
            "conclusion": "success",
            "created_at": "2026-11-14T00:01:00Z",
            "run_started_at": "2026-11-14T00:15:00Z",
            "updated_at": "2026-11-14T00:20:00Z",
        },
    ]
    ext_101_green = {
        "id": 101,
        "name": "ExtCheck",
        "app": {"slug": "external-ci"},
        "head_sha": head_a,
        "status": "completed",
        "conclusion": "success",
        "started_at": "2026-11-14T00:02:00Z",
        "completed_at": "2026-11-14T00:08:00Z",
    }

    def _run_claim_step(checks, *, sid, prior=None):
        ci_ev = ev.ci_events(REPO, pr_a, wf_fail_and_pass, checks, AGENT, pr_commit_shas=[head_a])
        pending_by_head = ev.pending_ci_runs_by_head(
            pr_a, wf_fail_and_pass, checks, pr_commit_shas=[head_a]
        )
        slot_starts = ev.slot_start_times_by_head(
            pr_a, wf_fail_and_pass, checks, pr_commit_shas=[head_a]
        )
        exec_starts = ev.execution_start_times(
            pr_a, wf_fail_and_pass, checks, pr_commit_shas=[head_a]
        )
        return ev.claim_checked_events(
            REPO,
            pr_a,
            ci_ev,
            [_checkin(sid, "2026-11-14T00:05:00Z", "All tests pass.")],
            AGENT,
            prior_claims=prior,
            pr_commit_shas=[head_a],
            pending_head_shas=frozenset(pending_by_head),
            pending_runs_by_head=pending_by_head,
            checked_head_shas={head_a},
            run_events_by_id={9951: "pull_request"},
            run_workflow_ids_by_id={9951: 501},
            slot_started_by_head=slot_starts,
            execution_started_at=exec_starts,
        )

    # 3a. created_at absent: Poll 1 observes id 102 queued without started_at -> stays open.
    ext_102_queued_no_created = {
        "id": 102,
        "name": "ExtCheck",
        "app": {"slug": "external-ci"},
        "head_sha": head_a,
        "status": "queued",
        "conclusion": None,
        "started_at": None,
        "completed_at": None,
    }
    evs_p1, recs_p1 = _run_claim_step([ext_101_green, ext_102_queued_no_created], sid=1280)
    assert [(e["status"], e["closed_by"]) for e in evs_p1] == [("open", None)]
    saved_1280 = json.loads(json.dumps(next(iter(recs_p1.values()))))
    assert [head_a, "check", 102, 1, None] in saved_1280["observed_queued_checks"]

    # Poll 2 (in_progress at 00:21 after JSON restore) -> still stays open.
    ext_102_running = {
        "id": 102,
        "name": "ExtCheck",
        "app": {"slug": "external-ci"},
        "head_sha": head_a,
        "status": "in_progress",
        "conclusion": None,
        "started_at": "2026-11-14T00:21:00Z",
        "completed_at": None,
    }
    evs_p2_run, _ = _run_claim_step(
        [ext_101_green, ext_102_running], sid=1280, prior={1280: saved_1280}
    )
    assert evs_p2_run == []

    # Poll 3a (fails at 00:25 after starting 00:21) -> must stay open (no backdated 00:20 close).
    ext_102_failed = {
        "id": 102,
        "name": "ExtCheck",
        "app": {"slug": "external-ci"},
        "head_sha": head_a,
        "status": "completed",
        "conclusion": "failure",
        "started_at": "2026-11-14T00:21:00Z",
        "completed_at": "2026-11-14T00:25:00Z",
    }
    evs_p3_fail, _ = _run_claim_step(
        [ext_101_green, ext_102_failed], sid=1280, prior={1280: saved_1280}
    )
    assert evs_p3_fail == []

    # Poll 3b (passes at 00:25 after starting 00:21) -> closes at 00:25 (not 00:20).
    ext_102_passed = dict(ext_102_failed, conclusion="success")
    evs_p3_pass, _ = _run_claim_step(
        [ext_101_green, ext_102_passed], sid=1280, prior={1280: saved_1280}
    )
    assert [(e["status"], e["closed_by"], e["observed_at"]) for e in evs_p3_pass] == [
        ("closed", "ci_passed", "2026-11-14T00:25:00Z")
    ]

    # 3b. created_at="00:16:00Z" (registered before 00:20, started 00:21, completed 00:25):
    ext_102_c16_fail = dict(ext_102_failed, created_at="2026-11-14T00:16:00Z")
    evs_c16_fail, _ = _run_claim_step([ext_101_green, ext_102_c16_fail], sid=1281)
    assert [(e["status"], e["closed_by"]) for e in evs_c16_fail] == [("open", None)]

    ext_102_c16_pass = dict(ext_102_passed, created_at="2026-11-14T00:16:00Z")
    evs_c16_pass, _ = _run_claim_step([ext_101_green, ext_102_c16_pass], sid=1282)
    assert [(e["status"], e["closed_by"], e["observed_at"]) for e in evs_c16_pass] == [
        ("open", None, "2026-11-14T00:10:00Z"),
        ("closed", "ci_passed", "2026-11-14T00:25:00Z"),
    ]

    # 3b-ii. Metadata changes across polls: Poll 1 sees id 102 queued with
    # created_at="00:16:00Z" and started_at=None; Poll 2 (in_progress) and Poll 3
    # (completed) omit created_at and only report started_at="00:21:00Z". Saved claim
    # preserves earliest registration 00:16 across queued -> running -> fail/pass!
    ext_102_queued_c16 = dict(ext_102_queued_no_created, created_at="2026-11-14T00:16:00Z")
    evs_c16_p1, recs_c16_p1 = _run_claim_step([ext_101_green, ext_102_queued_c16], sid=1286)
    assert [(e["status"], e["closed_by"]) for e in evs_c16_p1] == [("open", None)]
    saved_1286 = json.loads(json.dumps(next(iter(recs_c16_p1.values()))))
    assert [head_a, "check", 102, 1, "2026-11-14T00:16:00+00:00"] in saved_1286[
        "observed_queued_checks"
    ]
    evs_c16_p2_run, recs_c16_p2 = _run_claim_step(
        [ext_101_green, ext_102_running], sid=1286, prior={1286: saved_1286}
    )
    assert evs_c16_p2_run == []
    saved_1286_p2 = json.loads(json.dumps(next(iter(recs_c16_p2.values()))))
    evs_c16_p3_fail, _ = _run_claim_step(
        [ext_101_green, ext_102_failed], sid=1286, prior={1286: saved_1286_p2}
    )
    assert evs_c16_p3_fail == []
    evs_c16_p3_pass, _ = _run_claim_step(
        [ext_101_green, ext_102_passed], sid=1286, prior={1286: saved_1286_p2}
    )
    assert [(e["status"], e["closed_by"], e["observed_at"]) for e in evs_c16_p3_pass] == [
        ("closed", "ci_passed", "2026-11-14T00:25:00Z")
    ]

    # 3c. Known later registration created_at="00:20:15Z" allows 00:20 closure (even if
    # a later response omits created_at and only reports started_at="00:21:00Z").
    ext_102_c2015_fail = dict(ext_102_failed, created_at="2026-11-14T00:20:15Z")
    evs_c2015, _ = _run_claim_step([ext_101_green, ext_102_c2015_fail], sid=1283)
    assert [(e["status"], e["closed_by"], e["observed_at"]) for e in evs_c2015] == [
        ("open", None, "2026-11-14T00:10:00Z"),
        ("closed", "ci_passed", "2026-11-14T00:20:00Z"),
    ]
    saved_1287_later = dict(
        saved_1286,
        checkin_state_id=1287,
        observed_queued_checks=[[head_a, "check", 102, 1, "2026-11-14T00:20:15+00:00"]],
    )
    evs_c2015_omitted, _ = _run_claim_step(
        [ext_101_green, ext_102_failed], sid=1287, prior={1287: saved_1287_later}
    )
    assert [(e["status"], e["closed_by"], e["observed_at"]) for e in evs_c2015_omitted] == [
        ("closed", "ci_passed", "2026-11-14T00:20:00Z")
    ]

    # 3d. Truly later unrelated check (never observed queued, starts 00:35, fails 00:40)
    # still allows 00:20 closure.
    ext_103_late = {
        "id": 103,
        "name": "LateUnrelated",
        "app": {"slug": "external-ci"},
        "head_sha": head_a,
        "status": "completed",
        "conclusion": "failure",
        "started_at": "2026-11-14T00:35:00Z",
        "completed_at": "2026-11-14T00:40:00Z",
    }
    evs_late_unrel, _ = _run_claim_step([ext_101_green, ext_103_late], sid=1284)
    assert [(e["status"], e["closed_by"], e["observed_at"]) for e in evs_late_unrel] == [
        ("open", None, "2026-11-14T00:10:00Z"),
        ("closed", "ci_passed", "2026-11-14T00:20:00Z"),
    ]

    # 3e. End-to-end observer run_cycle + FingerprintStore persists observed_queued_checks
    # on an already-open saved claim across Poll 1 (queued) -> Poll 2 (failed).
    store_q = FingerprintStore(tmp_path / "queued_ext.sqlite3")
    store_q.put_open_claim(
        f"{RID}#3259:claim:1285",
        RID,
        3259,
        1285,
        {
            "agent_uuid": AGENT,
            "repo": REPO,
            "repo_id": RID,
            "pr": 3259,
            "checkin_state_id": 1285,
            "checkin_ts": "2026-11-14T00:05:00Z",
            "open_ci_ts": "2026-11-14T00:10:00Z",
            "head_sha": head_a,
            "excerpt": "All tests pass.",
            "ci_conclusion": "failure",
            "source": "actions",
            "workflow": "Tests",
            "workflow_id": 501,
            "run_id": 9951,
            "attempt": 1,
            "ci_event": "pull_request",
            "body_hash": "init",
            "body_had_claim": False,
            "body_line_hashes": [],
            "failing_slots": [["actions", "id:501", "pull_request"]],
        },
    )
    store_q.add(f"{RID}#3259:claim:1285:open", "github.claim_checked")

    class QueuedExtCycleReader(FakeReader):
        def __init__(self, ext_102):
            super().__init__(pulls=[pr_a])
            self._ext_102 = ext_102

        def commit_shas(self, repo, number):
            return [head_a]

        def workflow_runs(self, repo, branch):
            return [wf_fail_and_pass[1]]

        def run_attempt(self, repo, run_id, attempt):
            return wf_fail_and_pass[0]

        def check_runs(self, repo, sha):
            return [ext_101_green, self._ext_102] if sha == head_a else []

    tl_q = _StaticTimelineReader(
        {AGENT: [_checkin(1285, "2026-11-14T00:05:00Z", "All tests pass.")]}
    )
    posted_q1: list[dict] = []
    obs.run_cycle(
        QueuedExtCycleReader(ext_102_queued_no_created),
        [REPO],
        type("W", (), {"write": lambda self, e: (posted_q1.append(e), "written")[1]})(),
        seen=store_q.has,
        mark=store_q.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl_q,
        claim_store=store_q,
    )
    assert not [e for e in posted_q1 if e["type"] == "github.claim_checked"]
    restored_q = store_q.open_claims_for_pr(RID, 3259)[1285]
    assert [head_a, "check", 102, 1, None] in restored_q["observed_queued_checks"]

    posted_q2: list[dict] = []
    obs.run_cycle(
        QueuedExtCycleReader(ext_102_failed),
        [REPO],
        type("W", (), {"write": lambda self, e: (posted_q2.append(e), "written")[1]})(),
        seen=store_q.has,
        mark=store_q.add,
        since=SINCE,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        timeline_reader=tl_q,
        claim_store=store_q,
    )
    store_q.close()
    assert not [e for e in posted_q2 if e["type"] == "github.claim_checked"]

    # 4. Codex P1: missing start timestamp on a later external check in the same
    # slot (fail 00:10, pass 00:20, fail 00:25 with no started_at/created_at) must
    # block premature ci_passed closure at 00:20.
    ext_slot_checks = [
        {
            "id": 201,
            "name": "ExtGate",
            "app": {"slug": "external-ci"},
            "head_sha": head_a,
            "status": "completed",
            "conclusion": "failure",
            "started_at": "2026-11-14T00:01:00Z",
            "completed_at": "2026-11-14T00:10:00Z",
        },
        {
            "id": 202,
            "name": "ExtGate",
            "app": {"slug": "external-ci"},
            "head_sha": head_a,
            "status": "completed",
            "conclusion": "success",
            "started_at": "2026-11-14T00:12:00Z",
            "completed_at": "2026-11-14T00:20:00Z",
        },
        {
            "id": 203,
            "name": "ExtGate",
            "app": {"slug": "external-ci"},
            "head_sha": head_a,
            "status": "completed",
            "conclusion": "failure",
            "started_at": None,
            "completed_at": "2026-11-14T00:25:00Z",
        },
    ]
    ci_ext_missing_start = ev.ci_events(
        REPO, pr_a, [], ext_slot_checks, AGENT, pr_commit_shas=[head_a]
    )
    evs_missing_start, _ = ev.claim_checked_events(
        REPO,
        pr_a,
        ci_ext_missing_start,
        [_checkin(1290, "2026-11-14T00:05:00Z", "All tests pass.")],
        AGENT,
        pr_commit_shas=[head_a],
        checked_head_shas={head_a},
        slot_started_by_head=ev.slot_start_times_by_head(
            pr_a, [], ext_slot_checks, pr_commit_shas=[head_a]
        ),
        execution_started_at=ev.execution_start_times(
            pr_a, [], ext_slot_checks, pr_commit_shas=[head_a]
        ),
    )
    assert [(e["checkin_state_id"], e["status"], e["closed_by"]) for e in evs_missing_start] == [
        (1290, "open", None),
    ]

    # 5. Codex P2: qualified contrastive failure reports where the shared subject
    # precedes "but" ("Tests pass locally but fail in CI.") must be corrections,
    # never success claims.
    for qual_fail in (
        "Tests pass locally but fail in CI.",
        "Tests pass locally, but failed in CI.",
        "Tests pass locally but are failing on CI.",
        "All checks passed locally, however broke in CI.",
        "Build succeeded locally but timed out on GitHub Actions.",
        "Tests pass locally but didn't pass in CI.",
        "Tests pass locally but still red in CI.",
    ):
        assert ev.is_success_claim(qual_fail) is False
        assert ev.is_claim_correction(qual_fail) is True
    assert ev.is_success_claim("Added a helper for cases that fail in CI. All tests pass.") is True


def test_merged_pr_tested_head_and_stage2_claims_reconcile_post_merge_push(pr_open):
    """Integration regression across #3775 (tested_merge_head_sha) and Stage 2 claims.

    Verifies single timeline read, mandatory tested-tip check_runs coverage when
    the branch has a post-merge orphan push, accurate ``head_sha`` vs
    ``head_sha_at_observation`` on ``github.pr_merged``, and Stage 2 claim
    lifecycle consistency with no stale merged-head attribution.
    """
    tested_sha = "aaaa1111aaaa1111aaaa1111aaaa1111aaaa1111"
    orphan_sha = "bbbb2222bbbb2222bbbb2222bbbb2222bbbb2222"
    squash_sha = "cccc3333cccc3333cccc3333cccc3333cccc3333"
    merged_pr = dict(
        pr_open,
        number=4242,
        state="closed",
        draft=False,
        merged_at="2026-11-14T02:00:00Z",
        head={"ref": "gemini/merged-topic", "sha": orphan_sha},
    )

    class PostMergeCombinedReader(FakeReader):
        def __init__(self, *, ext_fail_on_tested: bool):
            super().__init__(pulls=[merged_pr])
            self._ext_fail = ext_fail_on_tested
            self.timeline_calls = 0
            self.check_calls: list[str] = []

        def commit_shas(self, repo, number):
            return [tested_sha]

        def timeline(self, repo, number):
            self.timeline_calls += 1
            return [
                {
                    "id": 9901,
                    "event": "merged",
                    "commit_id": squash_sha,
                    "created_at": "2026-11-14T02:00:00Z",
                }
            ]

        def workflow_runs(self, repo, branch):
            return [
                {
                    "id": 7501,
                    "workflow_id": 801,
                    "name": "Tests",
                    "event": "pull_request",
                    "status": "completed",
                    "conclusion": "success",
                    "head_sha": tested_sha,
                    "run_attempt": 2,
                    "created_at": "2026-11-14T01:05:00Z",
                    "run_started_at": "2026-11-14T01:40:00Z",
                    "updated_at": "2026-11-14T01:50:00Z",
                    "pull_requests": [{"number": 4242}],
                },
                {
                    "id": 7502,
                    "workflow_id": 802,
                    "name": "Orphan Guard",
                    "event": "push",
                    "status": "completed",
                    "conclusion": "failure",
                    "head_sha": orphan_sha,
                    "run_attempt": 1,
                    "created_at": "2026-11-14T02:20:00Z",
                    "run_started_at": "2026-11-14T02:20:00Z",
                    "updated_at": "2026-11-14T02:30:00Z",
                    "pull_requests": [],
                },
            ]

        def run_attempt(self, repo, run_id, attempt):
            assert (run_id, attempt) == (7501, 1)
            return {
                "id": 7501,
                "workflow_id": 801,
                "name": "Tests",
                "event": "pull_request",
                "status": "completed",
                "conclusion": "failure",
                "head_sha": tested_sha,
                "run_attempt": 1,
                "created_at": "2026-11-14T01:05:00Z",
                "run_started_at": "2026-11-14T01:05:00Z",
                "updated_at": "2026-11-14T01:20:00Z",
                "pull_requests": [{"number": 4242}],
            }

        def failed_jobs(self, repo, run_id, attempt):
            return ["pytest"]

        def check_runs(self, repo, sha):
            self.check_calls.append(sha)
            if self._ext_fail and sha == tested_sha:
                return [
                    {
                        "id": 8801,
                        "name": "External Security Gate",
                        "status": "completed",
                        "conclusion": "failure",
                        "head_sha": tested_sha,
                        "started_at": "2026-11-14T01:06:00Z",
                        "completed_at": "2026-11-14T01:55:00Z",
                        "app": {"slug": "sec-gate"},
                    }
                ]
            return []

        def comments(self, repo, number):
            return []

    checkins = [_checkin(1401, "2026-11-14T01:10:00Z", "All tests pass.")]

    # Case A: Pre-merge fail -> pre-merge passing rerun on tested_sha; post-merge
    # orphan push fails after merged_at.
    r_ok = PostMergeCombinedReader(ext_fail_on_tested=False)
    evs_ok, untrusted_ok, _ = obs.collect_pr_events(
        r_ok,
        REPO,
        merged_pr,
        AGENT,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        checkins=checkins,
    )
    assert untrusted_ok == 0
    assert r_ok.timeline_calls == 1
    assert orphan_sha in r_ok.check_calls and tested_sha in r_ok.check_calls
    merged_ev_ok = next(e for e in evs_ok if e["type"] == "github.pr_merged")
    assert merged_ev_ok["head_sha"] == tested_sha
    assert merged_ev_ok["head_sha_at_observation"] == orphan_sha
    assert merged_ev_ok["merge_commit_sha"] == squash_sha
    claims_ok = [e for e in evs_ok if e["type"] == "github.claim_checked"]
    assert [(c["checkin_state_id"], c["status"], c["closed_by"], c["head_sha"]) for c in claims_ok] == [
        (1401, "open", None, tested_sha),
        (1401, "closed", "ci_passed", tested_sha),
    ]

    # Case B: Unrecovered pre-merge external check failure on tested_sha blocks
    # merged head_sha attribution AND keeps Stage 2 claim open (no false close).
    r_fail = PostMergeCombinedReader(ext_fail_on_tested=True)
    evs_fail, _, _ = obs.collect_pr_events(
        r_fail,
        REPO,
        merged_pr,
        AGENT,
        trusted_apps={APP_ID: APP_ACTOR_ID},
        checkins=checkins,
    )
    assert r_fail.timeline_calls == 1
    merged_ev_fail = next(e for e in evs_fail if e["type"] == "github.pr_merged")
    assert "head_sha" not in merged_ev_fail
    assert merged_ev_fail["head_sha_at_observation"] == orphan_sha
    claims_fail = [e for e in evs_fail if e["type"] == "github.claim_checked"]
    assert [(c["checkin_state_id"], c["status"], c["closed_by"], c["head_sha"]) for c in claims_fail] == [
        (1401, "open", None, tested_sha),
    ]
