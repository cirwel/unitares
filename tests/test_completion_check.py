"""Tests for the advisory task completion check prototype."""

from copy import deepcopy

import pytest

from scripts.eval.completion_check import (
    CITED_ONLY,
    DEFAULT_FIXTURE,
    FAILING,
    MET,
    OBJECTION_STANDS,
    OPEN,
    STALE,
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
