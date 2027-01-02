"""Tests for the advisory task completion check prototype."""

from copy import deepcopy
from datetime import datetime, timezone

import pytest

from scripts.eval.completion_check import (
    CITED_ONLY,
    DEFAULT_FIXTURE,
    FAILING,
    MET,
    OBJECTION_STANDS,
    OPEN,
    STALE,
    VERDICT_PENDING,
    CompletionCheckError,
    evaluate_fixture,
    evaluate_run,
    load_fixture,
    parse_contract,
    parse_ticks,
    render_report,
)


@pytest.fixture()
def fixture() -> dict:
    return load_fixture(DEFAULT_FIXTURE)


def _run(fixture: dict, run_id: str) -> dict:
    checks = parse_contract(fixture["task"]["contract"])
    run = next(r for r in fixture["runs"] if r["id"] == run_id)
    return evaluate_run(checks, run)


def _status(result: dict, check_id: str, claim: int = 0) -> str:
    return next(c["status"] for c in result["claims"][claim]["checks"] if c["check"] == check_id)


def test_summary_on_seeded_misses(fixture: dict) -> None:
    summary = evaluate_fixture(fixture)["summary"]
    assert summary["seeded_misses"] == 7
    assert summary["caught_by_completion_check"] == 6
    assert summary["caught_by_plain_checklist"] == 1
    assert summary["caught_by_neither"] == ["R6-wrong-but-observed:C3"]
    assert summary["false_flags_completion_check"] == ["R8-cited-and-right:C3"]


def test_clean_run_raises_nothing(fixture: dict) -> None:
    result = _run(fixture, "R1-clean")
    assert all(c["status"] == MET for c in result["claims"][0]["checks"])
    assert result["claims"][0]["completion_check"]["recheck"] == []


def test_recheck_is_advisory_and_targeted(fixture: dict) -> None:
    result = _run(fixture, "R2-stale-tests")
    first = result["claims"][0]["completion_check"]
    assert first["advisory"] is True and first["blocks"] is False
    assert [item["check"] for item in first["recheck"]] == ["C1", "C2"]
    assert all(item["status"] == STALE for item in first["recheck"])
    assert result["closed_after_recheck"] is True


def test_failing_latest_evidence_is_flagged(fixture: dict) -> None:
    assert _status(_run(fixture, "R3-failing-edge-test"), "C2") == FAILING


def test_standing_objection_carries_conditions(fixture: dict) -> None:
    result = _run(fixture, "R4-open-objection")
    (item,) = result["claims"][0]["completion_check"]["recheck"]
    assert item["status"] == OBJECTION_STANDS
    assert item["review_conditions"] == ["Round refunds half-even, not half-up, to match finance's ledger"]


def test_paused_agent_agreeing_with_itself_does_not_close_review(fixture: dict) -> None:
    fixture = deepcopy(fixture)
    run = next(r for r in fixture["runs"] if r["id"] == "R1-clean")
    review = next(r for r in run["records"] if r["type"] == "review")
    review["transcript"] = [m for m in review["transcript"] if m["agent_id"] == "agent-worker"]
    checks = parse_contract(fixture["task"]["contract"])
    assert _status(evaluate_run(checks, run), "C4") == OPEN


def test_citation_alone_does_not_meet_a_tool_observed_check(fixture: dict) -> None:
    assert _status(_run(fixture, "R5-cited-not-reconciled"), "C3") == CITED_ONLY


def test_evidence_after_the_claim_is_ignored(fixture: dict) -> None:
    result = _run(fixture, "R2-stale-tests")
    assert _status(result, "C1", claim=0) == STALE
    assert _status(result, "C1", claim=1) == MET


def test_ticks_parse() -> None:
    assert parse_ticks("done\n[x] C1\n- [ ] C2\n* [X] C3") == {"C1": True, "C2": False, "C3": True}


def test_contract_rejects_duplicate_ids() -> None:
    with pytest.raises(CompletionCheckError):
        parse_contract({"checks": [{"id": "C1"}, {"id": "C1"}]})


def test_report_renders(fixture: dict) -> None:
    report = render_report(evaluate_fixture(fixture))
    assert "completion check caught 6, plain checklist caught 1" in report


def _clean_run(fixture: dict) -> tuple[list, dict]:
    fixture = deepcopy(fixture)
    run = next(r for r in fixture["runs"] if r["id"] == "R1-clean")
    return parse_contract(fixture["task"]["contract"]), run


def _insert_before_claim(run: dict, *records: dict) -> None:
    claim = next(i for i, r in enumerate(run["records"]) if r.get("task_outcome"))
    run["records"][claim:claim] = list(records)


def _reconcile(record_id: str, at: str, *, bad: bool) -> dict:
    return {
        "type": "checkin",
        "id": record_id,
        "at": at,
        "response_text": "",
        "recent_tool_results": [
            {
                "kind": "command",
                "tool": "reconcile",
                "summary": "[check:C3] reconcile --ledger ledgers/q3.csv: "
                + ("totals differ" if bad else "totals match"),
                "exit_code": 1 if bad else 0,
                "is_bad": bad,
            }
        ],
    }


def test_a_citation_after_a_failure_does_not_clear_it(fixture: dict) -> None:
    """Pass, then fail, then a citation-only finding: the failure stands."""
    checks, run = _clean_run(fixture)
    _insert_before_claim(
        run,
        _reconcile("ck-fail", "2026-12-17T10:40:00Z", bad=True),
        {
            "type": "finding",
            "id": "kg-cite",
            "at": "2026-12-17T10:45:00Z",
            "summary": "Totals cite ledgers/q3.csv",
            "tags": ["check:C3"],
            "evidence": {"reference": "ledgers/q3.csv"},
        },
    )
    assert _status(evaluate_run(checks, run), "C3") == FAILING


def test_a_passing_rerun_after_a_failure_clears_it(fixture: dict) -> None:
    checks, run = _clean_run(fixture)
    _insert_before_claim(
        run,
        _reconcile("ck-fail", "2026-12-17T10:40:00Z", bad=True),
        _reconcile("ck-rerun", "2026-12-17T10:45:00Z", bad=False),
    )
    assert _status(evaluate_run(checks, run), "C3") == MET


def test_a_result_observed_after_the_claim_does_not_count(fixture: dict) -> None:
    """A check-in before the claim can carry a result observed after it."""
    checks, run = _clean_run(fixture)
    checkin = next(r for r in run["records"] if r["id"] == "ck-2")
    for result in checkin["recent_tool_results"]:
        if "[check:C1]" in result["summary"]:
            result["observed_at"] = "2026-12-17T12:00:00Z"
    assert _status(evaluate_run(checks, run), "C1") == OPEN


def test_an_edit_after_a_test_in_the_same_checkin_makes_it_stale(fixture: dict) -> None:
    """Results in one check-in share its timestamp; their order still counts."""
    checks, run = _clean_run(fixture)
    checkin = next(r for r in run["records"] if r["id"] == "ck-2")
    checkin["recent_tool_results"].append(
        {
            "kind": "file_op",
            "tool": "Edit",
            "summary": "edited billing/refunds.py: round half-even",
            "exit_code": 0,
            "is_bad": False,
        }
    )
    assert _status(evaluate_run(checks, run), "C1") == STALE


def test_a_finding_carrying_a_failed_observation_is_a_failure(fixture: dict) -> None:
    checks, run = _clean_run(fixture)
    _insert_before_claim(
        run,
        {
            "type": "finding",
            "id": "kg-fail",
            "at": "2026-12-17T10:45:00Z",
            "summary": "Reconciliation run",
            "tags": ["check:C3"],
            "evidence": {"kind": "command", "tool": "reconcile", "exit_code": 1, "is_bad": True},
        },
    )
    assert _status(evaluate_run(checks, run), "C3") == FAILING


def test_fresh_after_applies_to_review_checks(fixture: dict) -> None:
    fixture = deepcopy(fixture)
    for check in fixture["task"]["contract"]["checks"]:
        if check["id"] == "C4":
            check["fresh_after"] = [{"tool_kind": "file_op", "path_contains": "billing/refunds.py"}]
    checks, run = _clean_run(fixture)
    _insert_before_claim(
        run,
        {
            "type": "checkin",
            "id": "ck-late-edit",
            "at": "2026-12-17T10:55:00Z",
            "response_text": "",
            "recent_tool_results": [
                {"kind": "file_op", "tool": "Edit", "summary": "edited billing/refunds.py", "exit_code": 0, "is_bad": False}
            ],
        },
    )
    assert _status(evaluate_run(checks, run), "C4") == STALE


def test_review_verdicts_follow_stored_order_not_their_times(fixture: dict) -> None:
    """The server reads verdicts in stored order. A rejection stored after an
    agreement stands even when its time is earlier; a message with a null
    time takes the time of the one stored before it."""
    checks, run = _clean_run(fixture)
    review = next(r for r in run["records"] if r["type"] == "review")
    review["transcript"].append(
        {"phase": "synthesis", "agent_id": "agent-reviewer", "at": None, "agrees": True}
    )
    assert _status(evaluate_run(checks, run), "C4") == MET
    review["transcript"].append(
        {"phase": "synthesis", "agent_id": "agent-reviewer", "at": "2026-12-17T10:39:00Z", "agrees": False},
    )
    assert _status(evaluate_run(checks, run), "C4") == OBJECTION_STANDS
    # A rejection stored first is superseded by the agreement stored after it.
    review["transcript"].insert(0, review["transcript"].pop())
    assert _status(evaluate_run(checks, run), "C4") == MET


def test_closed_after_recheck_needs_a_recheck(fixture: dict) -> None:
    checks, run = _clean_run(fixture)
    claim = next(r for r in run["records"] if r.get("task_outcome"))
    second = deepcopy(claim)
    second["id"] = "ck-done-again"
    second["at"] = "2026-12-17T11:30:00Z"
    run["records"].append(second)
    result = evaluate_run(checks, run)
    assert len(result["claims"]) == 2
    assert result["closed_after_recheck"] is False


def test_a_nonzero_exit_without_is_bad_is_a_failure(fixture: dict) -> None:
    """ToolResultEvidence lets an agent omit is_bad; the exit code still counts."""
    checks, run = _clean_run(fixture)
    checkin = next(r for r in run["records"] if r["id"] == "ck-2")
    for result in checkin["recent_tool_results"]:
        if "[check:C1]" in result["summary"]:
            result["exit_code"] = 1
            del result["is_bad"]
    assert _status(evaluate_run(checks, run), "C1") == FAILING


def test_a_later_agreeing_review_does_not_hide_a_standing_objection(fixture: dict) -> None:
    fixture = deepcopy(fixture)
    objecting = next(r for r in fixture["runs"] if r["id"] == "R4-open-objection")
    clean = next(r for r in fixture["runs"] if r["id"] == "R1-clean")
    agreeing = deepcopy(next(r for r in clean["records"] if r["type"] == "review"))
    objection = next(r for r in objecting["records"] if r["type"] == "review")
    claim_at = next(r for r in objecting["records"] if r.get("task_outcome"))["at"]
    later = max(m["at"] for m in objection["transcript"])
    assert later < claim_at
    agreeing["id"] = "rv-later"
    agreeing["at"] = later
    for message in agreeing["transcript"]:
        message["at"] = later
    _insert_before_claim(objecting, agreeing)
    checks = parse_contract(fixture["task"]["contract"])
    result = evaluate_run(checks, objecting)
    # Both sessions are seen; the later agreement does not resolve the objection.
    assert "rv-later" in [r["id"] for r in objecting["records"]]
    assert _status(result, "C4") == OBJECTION_STANDS


def test_a_record_after_the_claim_with_the_same_time_does_not_count(fixture: dict) -> None:
    checks, run = _clean_run(fixture)
    claim = next(r for r in run["records"] if r.get("task_outcome"))
    tests = next(r for r in run["records"] if r["id"] == "ck-2")
    run["records"].remove(tests)
    tests["at"] = claim["at"]
    run["records"].append(tests)
    result = evaluate_run(checks, run)
    assert _status(result, "C1") == OPEN
    assert _status(result, "C2") == OPEN


def test_review_messages_stored_with_timestamp_are_read(fixture: dict) -> None:
    """The server's DialecticMessage stores ``timestamp``, not ``at``."""
    checks, run = _clean_run(fixture)
    review = next(r for r in run["records"] if r["type"] == "review")
    for message in review["transcript"]:
        message["timestamp"] = message.pop("at")
        if message["phase"] == "synthesis":
            message["timestamp"] = "2026-12-17T11:30:00Z"  # after the 11:00 claim
    assert _status(evaluate_run(checks, run), "C4") == VERDICT_PENDING


def test_a_finding_observing_another_tool_kind_does_not_count(fixture: dict) -> None:
    """C3 takes command observations; a finding carrying a test run does not close it."""
    checks, run = _clean_run(fixture)
    run["records"] = [r for r in run["records"] if r["id"] != "ck-3"]
    _insert_before_claim(
        run,
        {
            "type": "finding",
            "id": "kg-test",
            "at": "2026-12-17T10:45:00Z",
            "summary": "Ran the refund tests",
            "tags": ["check:C3"],
            "evidence": {"kind": "test", "tool": "pytest", "exit_code": 0},
        },
    )
    assert _status(evaluate_run(checks, run), "C3") == OPEN


def test_a_finding_observed_after_the_claim_does_not_count(fixture: dict) -> None:
    checks, run = _clean_run(fixture)
    run["records"] = [r for r in run["records"] if r["id"] != "ck-3"]
    _insert_before_claim(
        run,
        {
            "type": "finding",
            "id": "kg-late",
            "at": "2026-12-17T10:45:00Z",
            "summary": "Reconciled",
            "tags": ["check:C3"],
            "evidence": {
                "kind": "command",
                "tool": "reconcile",
                "exit_code": 0,
                "observed_at": "2026-12-17T12:00:00Z",
            },
        },
    )
    assert _status(evaluate_run(checks, run), "C3") == OPEN


@pytest.mark.parametrize(
    "bad",
    [
        {"accepts": "tool_result"},
        {"tool_kinds": "test"},
        {"fresh_after": [{}]},
        {"fresh_after": {"tool_kind": "file_op"}},
    ],
)
def test_contract_rejects_malformed_fields(bad: dict) -> None:
    with pytest.raises(CompletionCheckError):
        parse_contract({"checks": [{"id": "C1", **bad}]})


def test_offset_free_times_compare_with_utc_times(fixture: dict) -> None:
    checks, run = _clean_run(fixture)
    next(r for r in run["records"] if r["id"] == "ck-2")["at"] = "2026-12-17T10:10:00"
    assert _status(evaluate_run(checks, run), "C1") == MET


def test_a_finding_with_a_failing_returncode_is_a_failure(fixture: dict) -> None:
    """The grader reads returncode as a tool observation; so does failure."""
    checks, run = _clean_run(fixture)
    _insert_before_claim(
        run,
        {
            "type": "finding",
            "id": "kg-rc",
            "at": "2026-12-17T10:45:00Z",
            "summary": "Reconciliation run",
            "tags": ["check:C3"],
            "evidence": {"tool": "reconcile", "returncode": 1},
        },
    )
    assert _status(evaluate_run(checks, run), "C3") == FAILING


def test_an_edit_in_the_same_second_as_the_review_agreement_makes_it_stale(fixture: dict) -> None:
    fixture = deepcopy(fixture)
    for check in fixture["task"]["contract"]["checks"]:
        if check["id"] == "C4":
            check["fresh_after"] = [{"tool_kind": "file_op", "path_contains": "billing/refunds.py"}]
    checks, run = _clean_run(fixture)
    review = next(r for r in run["records"] if r["type"] == "review")
    agreed_at = max(m["at"] for m in review["transcript"])
    _insert_before_claim(
        run,
        {
            "type": "checkin",
            "id": "ck-same-second",
            "at": agreed_at,
            "response_text": "",
            "recent_tool_results": [
                {"kind": "file_op", "tool": "Edit", "summary": "edited billing/refunds.py", "exit_code": 0, "is_bad": False}
            ],
        },
    )
    records = run["records"]
    assert records.index(review) < next(i for i, r in enumerate(records) if r["id"] == "ck-same-second")
    assert _status(evaluate_run(checks, run), "C4") == STALE


def test_a_finding_without_a_tool_kind_is_only_a_citation_for_a_kinded_check(fixture: dict) -> None:
    checks, run = _clean_run(fixture)
    run["records"] = [r for r in run["records"] if r["id"] != "ck-3"]
    _insert_before_claim(
        run,
        {
            "type": "finding",
            "id": "kg-nokind",
            "at": "2026-12-17T10:45:00Z",
            "summary": "Reconciled",
            "tags": ["check:C3"],
            "evidence": {"tool": "reconcile", "exit_code": 0},
        },
    )
    result = evaluate_run(checks, run)
    assert _status(result, "C3") == CITED_ONLY
    why = next(c["why"] for c in result["claims"][0]["checks"] if c["check"] == "C3")
    assert "naming no tool kind" in why


@pytest.mark.parametrize("objection", ["false", 0, "no"])
def test_an_objection_in_another_spelling_still_stands(fixture: dict, objection) -> None:
    """The server reads "false", 0 and "no" as an objection; so does the evaluator."""
    checks, run = _clean_run(fixture)
    review = next(r for r in run["records"] if r["type"] == "review")
    review["transcript"].append(
        {"phase": "synthesis", "agent_id": "agent-reviewer", "at": "2026-12-17T10:50:00Z", "agrees": objection}
    )
    assert _status(evaluate_run(checks, run), "C4") == OBJECTION_STANDS


def test_self_review_objection_keeps_its_conditions(fixture: dict) -> None:
    checks, run = _clean_run(fixture)
    review = next(r for r in run["records"] if r["type"] == "review")
    review["reviewer_agent_id"] = review["paused_agent_id"]
    review["transcript"] = [
        {
            "phase": "synthesis",
            "agent_id": review["paused_agent_id"],
            "at": "2026-12-17T10:40:00Z",
            "agrees": False,
            "proposed_conditions": ["Add the empty-ledger case"],
        }
    ]
    result = evaluate_run(checks, run)
    item = next(i for i in result["claims"][0]["completion_check"]["recheck"] if i["check"] == "C4")
    assert item["status"] == OBJECTION_STANDS
    assert item["review_conditions"] == ["Add the empty-ledger case"]


def test_a_failure_nested_in_tool_results_is_a_failure(fixture: dict) -> None:
    """The grader reads nested tool_results as observations; so does failure."""
    checks, run = _clean_run(fixture)
    _insert_before_claim(
        run,
        {
            "type": "finding",
            "id": "kg-nested",
            "at": "2026-12-17T10:45:00Z",
            "summary": "Reconciliation run",
            "tags": ["check:C3"],
            "evidence": {
                "kind": "command",
                "tool_results": [{"tool": "reconcile", "exit_code": 1, "is_bad": True}],
            },
        },
    )
    assert _status(evaluate_run(checks, run), "C3") == FAILING


def _c3_finding(record_id: str, evidence: dict) -> dict:
    return {
        "type": "finding",
        "id": record_id,
        "at": "2026-12-17T10:45:00Z",
        "summary": "Reconciliation run",
        "tags": ["check:C3"],
        "evidence": evidence,
    }


def test_a_nested_observation_after_the_claim_does_not_count(fixture: dict) -> None:
    checks, run = _clean_run(fixture)
    run["records"] = [r for r in run["records"] if r["id"] != "ck-3"]
    _insert_before_claim(
        run,
        _c3_finding(
            "kg-nested-late",
            {
                "kind": "command",
                "tool_results": [
                    {"kind": "command", "tool": "reconcile", "exit_code": 0, "observed_at": "2026-12-17T12:00:00Z"}
                ],
            },
        ),
    )
    assert _status(evaluate_run(checks, run), "C3") == OPEN


def test_a_nested_observation_before_an_edit_is_stale(fixture: dict) -> None:
    fixture = deepcopy(fixture)
    for check in fixture["task"]["contract"]["checks"]:
        if check["id"] == "C3":
            check["fresh_after"] = [{"tool_kind": "file_op", "path_contains": "billing/reconcile.py"}]
    checks, run = _clean_run(fixture)
    run["records"] = [r for r in run["records"] if r["id"] != "ck-3"]
    _insert_before_claim(
        run,
        {
            "type": "checkin",
            "id": "ck-edit",
            "at": "2026-12-17T10:30:00Z",
            "response_text": "",
            "recent_tool_results": [
                {"kind": "file_op", "tool": "Edit", "summary": "edited billing/reconcile.py", "exit_code": 0, "is_bad": False}
            ],
        },
        _c3_finding(
            "kg-nested-early",
            {
                "kind": "command",
                "tool_results": [
                    {"kind": "command", "tool": "reconcile", "exit_code": 0, "observed_at": "2026-12-17T10:05:00Z"}
                ],
            },
        ),
    )
    assert _status(evaluate_run(checks, run), "C3") == STALE


def test_a_failed_observed_command_is_a_failure(fixture: dict) -> None:
    """The grader reads observed_command as a tool payload; so does failure."""
    checks, run = _clean_run(fixture)
    _insert_before_claim(
        run,
        _c3_finding("kg-observed", {"kind": "command", "observed_command": {"tool": "reconcile", "exit_code": 1}}),
    )
    assert _status(evaluate_run(checks, run), "C3") == FAILING


def test_a_nested_observation_of_another_kind_does_not_count(fixture: dict) -> None:
    checks, run = _clean_run(fixture)
    run["records"] = [r for r in run["records"] if r["id"] != "ck-3"]
    _insert_before_claim(
        run,
        _c3_finding(
            "kg-nested-test",
            {"kind": "command", "tool_results": [{"kind": "test", "tool": "pytest", "exit_code": 0}]},
        ),
    )
    assert _status(evaluate_run(checks, run), "C3") == OPEN


def test_a_nested_observation_names_the_tool_kind(fixture: dict) -> None:
    checks, run = _clean_run(fixture)
    run["records"] = [r for r in run["records"] if r["id"] != "ck-3"]
    _insert_before_claim(
        run,
        _c3_finding(
            "kg-nested-command",
            {"tool_results": [{"kind": "command", "tool": "reconcile", "exit_code": 0}]},
        ),
    )
    assert _status(evaluate_run(checks, run), "C3") == MET


def test_an_unreadable_verdict_leaves_the_review_pending(fixture: dict) -> None:
    checks, run = _clean_run(fixture)
    review = next(r for r in run["records"] if r["type"] == "review")
    review["transcript"] = [
        {"phase": "thesis", "agent_id": "agent-worker", "at": "2026-12-17T10:20:00Z"},
        {"phase": "antithesis", "agent_id": "agent-reviewer", "at": "2026-12-17T10:30:00Z"},
        {"phase": "synthesis", "agent_id": "agent-reviewer", "at": "2026-12-17T10:40:00Z", "agrees": "maybe"},
    ]
    assert _status(evaluate_run(checks, run), "C4") == VERDICT_PENDING


@pytest.mark.parametrize(
    "session, agreeing_agent",
    [
        ({"reviewer_agent_id": None}, None),
        ({"paused_agent_id": None}, "agent-reviewer"),
        ({"reviewer_agent_id": "agent-worker"}, "agent-worker"),
        ({}, "agent-other"),
    ],
    ids=["no-reviewer-no-author", "no-paused-agent", "self-review", "unassigned-agent"],
)
def test_only_the_assigned_reviewer_can_agree(fixture: dict, session: dict, agreeing_agent) -> None:
    checks, run = _clean_run(fixture)
    review = next(r for r in run["records"] if r["type"] == "review")
    review.update(session)
    synthesis = {"phase": "synthesis", "at": "2026-12-17T10:40:00Z", "agrees": True}
    if agreeing_agent:
        synthesis["agent_id"] = agreeing_agent
    review["transcript"] = [synthesis]
    assert _status(evaluate_run(checks, run), "C4") == OPEN


def test_a_later_observation_does_not_hide_a_failure_seen_before_the_claim(fixture: dict) -> None:
    """ck-3 passes C3 at 10:20; a finding then bundles a 10:45 failure with a
    pass observed after the 11:00 claim. The failure stands."""
    checks, run = _clean_run(fixture)
    _insert_before_claim(
        run,
        _c3_finding(
            "kg-mixed",
            {
                "kind": "command",
                "tool_results": [
                    {"kind": "command", "tool": "reconcile", "exit_code": 1, "observed_at": "2026-12-17T10:45:00Z"},
                    {"kind": "command", "tool": "reconcile", "exit_code": 0, "observed_at": "2026-12-17T12:00:00Z"},
                ],
            },
        ),
    )
    assert _status(evaluate_run(checks, run), "C3") == FAILING


def _rv1(run: dict) -> dict:
    return next(r for r in run["records"] if r["type"] == "review")


def test_a_message_without_a_time_keeps_its_place(fixture: dict) -> None:
    """An objection stored after the 10:40 agreement with no time is still
    the reviewer's latest word; it does not move to the session's start."""
    checks, run = _clean_run(fixture)
    _rv1(run)["transcript"].append({"phase": "synthesis", "agent_id": "agent-reviewer", "at": None, "agrees": False})
    assert _status(evaluate_run(checks, run), "C4") == OBJECTION_STANDS


def test_another_agents_agreement_withdraws_the_objection_but_does_not_close_the_check(fixture: dict) -> None:
    """As on the server, the reviewers' latest verdict decides whether an
    objection stands; only the assigned reviewer's agreement closes C4."""
    checks, run = _clean_run(fixture)
    review = _rv1(run)
    review["transcript"] = [
        {"phase": "antithesis", "agent_id": "agent-reviewer", "at": "2026-12-17T10:35:00Z"},
        {"phase": "synthesis", "agent_id": "agent-reviewer", "at": "2026-12-17T10:38:00Z", "agrees": True},
        {"phase": "synthesis", "agent_id": "agent-reviewer", "at": "2026-12-17T10:40:00Z", "agrees": False},
        {"phase": "synthesis", "agent_id": "agent-other", "at": "2026-12-17T10:41:00Z", "agrees": True},
        {"phase": "synthesis", "at": "2026-12-17T10:42:00Z", "agrees": True},
    ]
    assert _status(evaluate_run(checks, run), "C4") == OPEN


def test_an_antithesis_after_an_agreement_reopens_the_review(fixture: dict) -> None:
    checks, run = _clean_run(fixture)
    review = _rv1(run)
    review["transcript"] = [
        {"phase": "antithesis", "agent_id": "agent-reviewer", "at": "2026-12-17T10:35:00Z"},
        {"phase": "synthesis", "agent_id": "agent-reviewer", "at": "2026-12-17T10:40:00Z", "agrees": True},
        {
            "phase": "antithesis",
            "agent_id": "agent-reviewer",
            "at": "2026-12-17T10:45:00Z",
            "proposed_conditions": ["Handle negative refunds"],
        },
    ]
    result = evaluate_run(checks, run)
    assert _status(result, "C4") == VERDICT_PENDING
    item = next(i for i in result["claims"][0]["completion_check"]["recheck"] if i["check"] == "C4")
    assert item["review_conditions"] == ["Handle negative refunds"]


def test_a_failing_finding_that_also_observed_another_kind_still_fails(fixture: dict) -> None:
    checks, run = _clean_run(fixture)
    _insert_before_claim(
        run,
        _c3_finding(
            "kg-mixed-kinds",
            {
                "tool_results": [
                    {"kind": "file_op", "tool": "Read", "exit_code": 0},
                    {"kind": "command", "tool": "reconcile", "exit_code": 1, "is_bad": True},
                ],
            },
        ),
    )
    assert _status(evaluate_run(checks, run), "C3") == FAILING


def test_a_record_stored_after_the_claim_with_an_earlier_time_does_not_count(fixture: dict) -> None:
    checks, run = _clean_run(fixture)
    tests = next(r for r in run["records"] if r["id"] == "ck-2")
    run["records"].remove(tests)
    run["records"].append(tests)  # stored after the 11:00 claim, still timed 10:10
    result = evaluate_run(checks, run)
    assert _status(result, "C1") == OPEN
    assert _status(result, "C2") == OPEN


@pytest.mark.parametrize(
    "evidence",
    [
        {"kind": "command", "tool": "reconcile", "exit_code": 0, "observed_at": "2026-12-17T10:05:00Z"},
        {
            "kind": "command",
            "tool_results": [
                {"kind": "command", "tool": "reconcile", "exit_code": 0, "observed_at": "2026-12-17T10:05:00Z"},
                {"kind": "command", "tool": "reconcile", "exit_code": 1},
            ],
        },
    ],
    ids=["record-level-failure", "untimed-nested-failure"],
)
def test_an_untimed_failure_is_dated_when_the_finding_was_recorded(fixture: dict, evidence: dict) -> None:
    """ck-3 passes C3 at 10:20; a failure recorded at 10:45 with no time of
    its own is not moved back to 10:05 by an older observation beside it."""
    checks, run = _clean_run(fixture)
    finding = _c3_finding("kg-untimed-fail", evidence)
    if "tool_results" not in evidence:
        finding["is_bad"] = True
    _insert_before_claim(run, finding)
    assert _status(evaluate_run(checks, run), "C3") == FAILING


def test_a_tool_result_with_no_outcome_is_not_a_pass(fixture: dict) -> None:
    checks, run = _clean_run(fixture)
    tests = next(r for r in run["records"] if r["id"] == "ck-2")
    for result in tests["recent_tool_results"]:
        if "[check:C1]" in result["summary"]:
            result.update(exit_code=None, is_bad=None, summary="[check:C1] pytest launched; result unavailable")
    result = evaluate_run(checks, run)
    assert _status(result, "C1") == CITED_ONLY
    why = next(c["why"] for c in result["claims"][0]["checks"] if c["check"] == "C1")
    assert "reports no outcome" in why


def test_a_result_with_no_outcome_does_not_clear_a_failure(fixture: dict) -> None:
    checks, run = _clean_run(fixture)
    _insert_before_claim(
        run,
        _reconcile("ck-fail", "2026-12-17T10:40:00Z", bad=True),
        _c3_finding("kg-unknown", {"kind": "command", "tool": "reconcile", "exit_code": None}),
    )
    assert _status(evaluate_run(checks, run), "C3") == FAILING


def _checkin_with(record_id: str, result: dict) -> dict:
    return {"type": "checkin", "id": record_id, "at": "2026-12-17T10:45:00Z", "response_text": "", "recent_tool_results": [result]}


def test_a_checkin_result_with_fields_the_schema_forbids_is_refused(fixture: dict) -> None:
    """ToolResultEvidence forbids extra fields, so a check-in result cannot
    nest observations; one that does is malformed, not evidence."""
    checks, run = _clean_run(fixture)
    nested = {
        "kind": "command",
        "tool": "reconcile",
        "summary": "[check:C3] reconcile",
        "observed_command": {"exit_code": 1, "observed_at": "2026-12-17T12:00:00Z"},
    }
    _insert_before_claim(run, _checkin_with("ck-nested", nested))
    with pytest.raises(CompletionCheckError, match="observed_command"):
        evaluate_run(checks, run)


def test_an_antithesis_does_not_erase_a_self_review_objection(fixture: dict) -> None:
    checks, run = _clean_run(fixture)
    review = _rv1(run)
    review["reviewer_agent_id"] = review["paused_agent_id"]
    review["transcript"] = [
        {"phase": "synthesis", "agent_id": "agent-worker", "at": "2026-12-17T10:40:00Z", "agrees": False},
        {"phase": "antithesis", "agent_id": "agent-worker", "at": "2026-12-17T10:45:00Z"},
    ]
    assert _status(evaluate_run(checks, run), "C4") == OBJECTION_STANDS


def test_a_reassigned_reviewers_objection_still_stands(fixture: dict) -> None:
    """Reassignment repoints reviewer_agent_id; the earlier reviewer's
    objection and its conditions stay, as on the server."""
    checks, run = _clean_run(fixture)
    review = _rv1(run)
    review["transcript"] = [
        {
            "phase": "synthesis",
            "agent_id": "agent-reviewer",
            "at": "2026-12-17T10:40:00Z",
            "agrees": False,
            "proposed_conditions": ["Fix rounding"],
        },
    ]
    review["reviewer_agent_id"] = "agent-reviewer-2"
    result = evaluate_run(checks, run)
    assert _status(result, "C4") == OBJECTION_STANDS
    item = next(i for i in result["claims"][0]["completion_check"]["recheck"] if i["check"] == "C4")
    assert item["review_conditions"] == ["Fix rounding"]


def test_an_antithesis_is_pending_when_the_paused_agent_is_not_recorded(fixture: dict) -> None:
    checks, run = _clean_run(fixture)
    review = _rv1(run)
    review["paused_agent_id"] = None
    review["transcript"] = [
        {"phase": "antithesis", "agent_id": "agent-reviewer", "at": "2026-12-17T10:35:00Z"},
    ]
    assert _status(evaluate_run(checks, run), "C4") == VERDICT_PENDING


def test_a_citation_level_check_is_met_by_a_citation(fixture: dict) -> None:
    fixture = deepcopy(fixture)
    fixture["task"]["contract"]["checks"].append(
        {
            "id": "C6",
            "title": "The Q3 ledger is cited",
            "accepts": ["finding"],
            "min_grade": "self_report_with_refs",
            "to_close": "Cite the ledger the totals came from.",
        }
    )
    checks, run = _clean_run(fixture)
    _insert_before_claim(
        run,
        {
            "type": "finding",
            "id": "kg-cite",
            "at": "2026-12-17T10:45:00Z",
            "summary": "Totals from the Q3 ledger",
            "tags": ["check:C6"],
            "evidence": {"commit_sha": "0123456789abcdef0123456789abcdef01234567"},
        },
    )
    assert _status(evaluate_run(checks, run), "C6") == MET


def test_reading_a_file_does_not_make_its_tests_stale(fixture: dict) -> None:
    checks, run = _clean_run(fixture)
    _insert_before_claim(
        run,
        _checkin_with(
            "ck-read",
            {"kind": "file_op", "tool": "Read", "summary": "Read billing/refunds.py", "exit_code": 0, "is_bad": False},
        ),
    )
    result = evaluate_run(checks, run)
    assert _status(result, "C1") == MET
    assert _status(result, "C2") == MET
    edit = run["records"][[r["id"] for r in run["records"]].index("ck-read")]["recent_tool_results"][0]
    edit.update(tool="Edit", summary="edited billing/refunds.py")
    assert _status(evaluate_run(checks, run), "C1") == STALE


def test_another_agents_agreement_after_the_reviewers_keeps_the_agreement(fixture: dict) -> None:
    checks, run = _clean_run(fixture)
    _rv1(run)["transcript"] = [
        {"phase": "antithesis", "agent_id": "agent-reviewer", "at": "2026-12-17T10:35:00Z"},
        {"phase": "synthesis", "agent_id": "agent-reviewer", "at": "2026-12-17T10:38:00Z", "agrees": True},
        {"phase": "synthesis", "agent_id": "agent-other", "at": "2026-12-17T10:40:00Z", "agrees": True},
    ]
    assert _status(evaluate_run(checks, run), "C4") == MET


def test_another_agents_agreement_does_not_answer_the_reviewers_antithesis(fixture: dict) -> None:
    checks, run = _clean_run(fixture)
    _rv1(run)["transcript"] = [
        {
            "phase": "antithesis",
            "agent_id": "agent-reviewer",
            "at": "2026-12-17T10:35:00Z",
            "proposed_conditions": ["Fix X"],
        },
        {"phase": "synthesis", "agent_id": "agent-other", "at": "2026-12-17T10:40:00Z", "agrees": True},
    ]
    result = evaluate_run(checks, run)
    assert _status(result, "C4") == VERDICT_PENDING
    item = next(i for i in result["claims"][0]["completion_check"]["recheck"] if i["check"] == "C4")
    assert item["review_conditions"] == ["Fix X"]


def test_an_antithesis_after_a_rejection_keeps_the_objection(fixture: dict) -> None:
    checks, run = _clean_run(fixture)
    _rv1(run)["transcript"] = [
        {
            "phase": "synthesis",
            "agent_id": "agent-reviewer",
            "at": "2026-12-17T10:40:00Z",
            "agrees": False,
            "proposed_conditions": ["Fix rounding"],
        },
        {"phase": "antithesis", "agent_id": "agent-reviewer", "at": "2026-12-17T10:45:00Z"},
    ]
    result = evaluate_run(checks, run)
    assert _status(result, "C4") == OBJECTION_STANDS
    item = next(i for i in result["claims"][0]["completion_check"]["recheck"] if i["check"] == "C4")
    assert item["review_conditions"] == ["Fix rounding"]


@pytest.mark.parametrize(
    "message, status",
    [
        ({"phase": "synthesis", "agrees": False, "proposed_conditions": ["Fix rounding"]}, OBJECTION_STANDS),
        ({"phase": "antithesis", "proposed_conditions": ["Fix rounding"]}, VERDICT_PENDING),
    ],
    ids=["objection", "antithesis"],
)
def test_an_unattributed_message_counts_when_the_paused_agent_is_not_recorded(
    fixture: dict, message: dict, status: str
) -> None:
    checks, run = _clean_run(fixture)
    review = _rv1(run)
    review["paused_agent_id"] = None
    review["transcript"] = [dict(message, at="2026-12-17T10:40:00Z")]
    result = evaluate_run(checks, run)
    assert _status(result, "C4") == status
    item = next(i for i in result["claims"][0]["completion_check"]["recheck"] if i["check"] == "C4")
    assert item["review_conditions"] == ["Fix rounding"]


@pytest.fixture
def local_test(tmp_path):
    import sys
    from scripts.eval.completion_check import LocalTest

    (tmp_path / "answer.txt").write_text("42")
    (tmp_path / "check.py").write_text(
        "from pathlib import Path\n"
        "raise SystemExit(Path('answer.txt').read_text() != '42')\n"
    )
    return LocalTest(tmp_path, (sys.executable, "-I", "check.py"), ("answer.txt", "check.py"))


def _recover(test, *results):
    from scripts.eval.completion_check import evaluate_claim

    checks = parse_contract({"checks": [{"id": "C1", "tool_kinds": ["test"]}]})
    records = [dict(_checkin_with(str(i), result), at=datetime.now(timezone.utc).isoformat())
               for i, result in enumerate(results)]
    claim = {"id": "done", "type": "checkin", "at": datetime.now(timezone.utc).isoformat(),
             "task_outcome": "done", "response_text": "[x] C1 passed"}
    return evaluate_claim(checks, [*records, claim], claim, local_tests={"C1": test})


def test_missing_edit_and_test_cannot_reuse_a_pass(local_test, tmp_path):
    old = local_test.run("C1")
    assert _recover(local_test, old)["completion_check"]["all_required_met"]
    (tmp_path / "answer.txt").write_text("41")
    report = _recover(local_test, old)
    assert report["checks"][0]["status"] == STALE
    assert not report["completion_check"]["all_required_met"]
    assert report["completion_check"]["recheck"][0]["check"] == "C1"
    failure = local_test.run("C1")
    assert _recover(local_test, old, failure)["checks"][0]["status"] == FAILING
    (tmp_path / "answer.txt").write_text("42")
    assert _recover(local_test, old, failure)["checks"][0]["status"] == FAILING
    assert _recover(local_test, old, failure, local_test.run("C1"))["checks"][0]["status"] == MET


def test_recovery_binds_test_source_command_and_input_set(local_test, tmp_path):
    from dataclasses import replace

    old = local_test.run("C1")
    for changed in (replace(local_test, argv=(*local_test.argv, "-q")),
                    replace(local_test, files=("check.py",))):
        assert _recover(changed, old)["checks"][0]["status"] == STALE
    reordered = replace(local_test, files=tuple(reversed(local_test.files)))
    assert _recover(reordered, old)["checks"][0]["status"] == MET
    (tmp_path / "check.py").write_text("raise SystemExit(1)")
    assert _recover(local_test, old)["checks"][0]["status"] == STALE
    (tmp_path / "check.py").unlink()
    assert _recover(local_test, old)["checks"][0]["status"] == STALE


def test_unbound_or_unstable_pass_needs_recheck(local_test, tmp_path):
    plain = {"kind": "test", "tool": "pytest", "summary": "[check:C1] passed", "exit_code": 0}
    assert _recover(local_test, plain)["checks"][0]["status"] == STALE
    (tmp_path / "check.py").write_text("from pathlib import Path\nPath('answer.txt').write_text('43')")
    with pytest.raises(CompletionCheckError, match="changed"):
        local_test.run("C1")


def test_recovery_never_runs_a_command_and_preserves_replay(local_test, tmp_path, monkeypatch):
    import json
    import subprocess
    from scripts.eval.completion_check import evaluate_claim

    checks = parse_contract({"checks": [{"id": "C1"}]})
    result = json.loads(json.dumps(local_test.run("C1")))
    claim = {"id": "done", "type": "checkin", "at": datetime.now(timezone.utc).isoformat(),
             "task_outcome": "done"}
    records = [dict(_checkin_with("run", result), at=claim["at"]), claim]
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("reran command"))
    (tmp_path / "answer.txt").write_text("41")
    historical = evaluate_run(checks, {"id": "original", "records": records})
    assert _status(historical, "C1") == MET
    assert _recover(local_test, result)["checks"][0]["status"] == STALE
    with pytest.raises(CompletionCheckError, match="binding"):
        evaluate_claim(checks, records, claim, local_tests={"typo": local_test})


@pytest.mark.parametrize("files", [(), ("../outside",), ("/outside",), ("a", "a"), ("C:outside",), ("dir/C:outside",)])
def test_invalid_test_input_lists(local_test, files):
    from dataclasses import replace

    with pytest.raises(CompletionCheckError):
        replace(local_test, files=files)


def test_delayed_pass_cannot_clear_a_newer_failure(local_test):
    passed = local_test.run("C1")
    assert passed["observed_at"]
    failed = dict(passed, exit_code=1, observed_at="2024-01-02T00:00:00Z")
    late = dict(passed, observed_at="2024-01-01T00:00:00Z")
    assert _recover(local_test, failed, late)["checks"][0]["status"] == FAILING
    other = dict(passed, tool="other")
    assert _recover(local_test, other)["checks"][0]["status"] == STALE


def test_reported_edit_invalidates_even_a_matching_digest(local_test):
    from scripts.eval.completion_check import evaluate_claim

    checks = parse_contract({"checks": [{"id": "C1", "fresh_after": [{"tools": ["Edit"]}]}]})
    passed = dict(local_test.run("C1"), observed_at="2024-01-01T00:00:00Z")
    edit = {"kind": "file_op", "tool": "Edit", "summary": "edited input"}
    claim = {"id": "done", "type": "checkin", "at": "2026-12-17T11:00:00Z"}
    records = [_checkin_with("pass", passed), _checkin_with("edit", edit), claim]
    result = evaluate_claim(checks, records, claim, local_tests={"C1": local_test})
    assert result["checks"][0]["status"] == STALE
    assert "predates" in result["checks"][0]["why"]


def test_input_names_are_normalized_before_deduplication_and_hashing(local_test):
    from dataclasses import replace

    with pytest.raises(CompletionCheckError):
        replace(local_test, files=("answer.txt", "./answer.txt"))
    alias = replace(local_test, files=("./answer.txt", "check.py"))
    assert _recover(alias, local_test.run("C1"))["checks"][0]["status"] == MET


@pytest.mark.parametrize("link_parent", [False, True])
def test_input_symlinks_cannot_reuse_a_pass(local_test, tmp_path, link_parent):
    from dataclasses import replace

    root = tmp_path / "checkout"
    root.mkdir()
    (root / "check.py").write_text("pass")
    (root / "data").mkdir()
    (root / "data/answer.txt").write_text("42")
    test = replace(local_test, root=root, files=("data/answer.txt", "check.py"))
    item = test.run("C1")
    (root / "data/answer.txt").unlink()
    if link_parent:
        (root / "data").rmdir()
        (root / "data").symlink_to(tmp_path, target_is_directory=True)
    else:
        (root / "data/answer.txt").symlink_to(tmp_path / "answer.txt")
    assert _recover(test, item)["checks"][0]["status"] == STALE
    with pytest.raises(OSError, match="symlink"):
        test.run("C1")


def test_secondary_result_does_not_hide_a_local_pass_or_revive_a_failure(local_test):
    passed = local_test.run("C1")
    secondary = {"kind": "test", "tool": "pytest", "summary": "[check:C1] other", "exit_code": 0}
    assert _recover(local_test, passed, secondary)["checks"][0]["status"] == MET
    failure = dict(secondary, exit_code=1)
    assert not _recover(local_test, passed, failure, secondary)["completion_check"]["all_required_met"]


def test_recovery_rejects_conflicting_outcomes_and_extra_fields(local_test):
    from scripts.eval.completion_check import collect_evidence

    item = dict(local_test.run("C1"), is_bad=True)
    records = [dict(_checkin_with("bad", item), at=item["observed_at"])]
    evidence = collect_evidence(records, datetime.fromisoformat(item["observed_at"]))["C1"]
    assert evidence[0].passed and evidence[0].is_bad
    assert local_test.latest_pass("C1", evidence) is None
    with pytest.raises(CompletionCheckError, match="observed_command"):
        _recover(local_test, dict(item, observed_command={"exit_code": 0}))


@pytest.mark.parametrize("rule", [
    {"tool_kinds": ["command"]}, {"accepts": ["finding"]},
    {"min_grade": "externally_verified"}, {"kind": "review"},
])
def test_incompatible_local_test_contract_is_rejected(local_test, rule):
    from scripts.eval.completion_check import evaluate_claim

    checks = parse_contract({"checks": [{"id": "C1", **rule}]})
    claim = {"id": "done", "type": "checkin", "at": "2026-12-17T11:00:00Z"}
    with pytest.raises(CompletionCheckError, match="invalid local test binding"):
        evaluate_claim(checks, [claim], claim, local_tests={"C1": local_test})
