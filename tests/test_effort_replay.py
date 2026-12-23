"""Tests for the replay of incidents where effort ran without a result."""

from copy import deepcopy

import pytest

from scripts.eval.effort_replay import (
    BUSY_NO_OUTSIDE_RESULT,
    DEFAULT_FIXTURE,
    DEFAULT_REPORT,
    NOTHING_RECORDED,
    OUTSIDE_RESULT_SEEN,
    RUNNING_OVER_DECLARED,
    SAME_FAILURE_NO_SUCCESS,
    SESSION_NOT_IDENTIFIED,
    UNREMARKABLE,
    ReplayError,
    evaluate,
    load_fixture,
    read_recorded,
    read_tally,
    render_report,
    validate_fixture,
)


@pytest.fixture
def fixture() -> dict:
    return load_fixture(DEFAULT_FIXTURE)


def test_recorded_rows_do_not_separate_the_incidents(fixture: dict) -> None:
    result = evaluate(fixture)

    view = result["recorded_view"]
    assert view["separates"] is False
    assert view["shared_readings"] == [BUSY_NO_OUTSIDE_RESULT]
    assert view["incident_readings"] == {
        "signin-sweep-2026-12-06": BUSY_NO_OUTSIDE_RESULT,
        "billing-refusals-2026-12-10": NOTHING_RECORDED,
        "orphan-workers-2026-12-21": SESSION_NOT_IDENTIFIED,
    }
    assert result["incidents_with_nothing_recorded"] == ["billing-refusals-2026-12-10"]
    assert result["incidents_with_session_not_identified"] == ["orphan-workers-2026-12-21"]


def test_starter_tallies_separate_every_incident_from_every_control(fixture: dict) -> None:
    result = evaluate(fixture)

    view = result["tally_view"]
    assert view["separates"] is True
    assert view["incident_readings"] == {
        "signin-sweep-2026-12-06": SAME_FAILURE_NO_SUCCESS,
        "billing-refusals-2026-12-10": SAME_FAILURE_NO_SUCCESS,
        "orphan-workers-2026-12-21": RUNNING_OVER_DECLARED,
    }
    assert set(view["control_readings"].values()) == {UNREMARKABLE}


def test_result_states_what_is_measured_and_what_is_constructed(fixture: dict) -> None:
    result = evaluate(fixture)

    assert result["classification"]["tally_basis"] == "constructed"
    assert result["classification"]["detection_performance_evaluated"] is False
    by_id = {case["id"]: case for case in result["cases"]}
    for case in by_id.values():
        assert case["tally_basis"] == "constructed"
    assert {c["id"]: c["recorded_basis"] for c in by_id.values() if c["kind"] == "incident"} == {
        "signin-sweep-2026-12-06": "measured",
        "billing-refusals-2026-12-10": "measured",
        "orphan-workers-2026-12-21": "not_identified",
    }
    assert {c["recorded_basis"] for c in by_id.values() if c["kind"] == "control"} == {"constructed"}


def test_base_rate_shows_the_recorded_reading_is_the_ordinary_one(fixture: dict) -> None:
    base = evaluate(fixture)["base_rate"]

    assert base["basis"] == "measured"
    assert (base["busy_agent_hours"], base["busy_without_outside_result"]) == (942, 883)
    assert base["share_without_outside_result"] == 0.937


def test_an_outside_result_changes_the_recorded_reading(fixture: dict) -> None:
    recorded = deepcopy(fixture["cases"][0]["recorded"])
    recorded["outside_results"] = 1

    assert read_recorded(recorded, fixture["rules"]) == OUTSIDE_RESULT_SEEN


def test_an_outside_result_counts_even_without_check_ins(fixture: dict) -> None:
    job = next(c for c in fixture["cases"] if c["id"] == "billing-refusals-2026-12-10")
    recorded = {**job["recorded"], "outside_results": 1}

    assert read_recorded(job["recorded"], fixture["rules"]) == NOTHING_RECORDED
    assert read_recorded(recorded, fixture["rules"]) == OUTSIDE_RESULT_SEEN


def test_a_self_reported_result_alone_is_not_nothing(fixture: dict) -> None:
    job = next(c for c in fixture["cases"] if c["id"] == "billing-refusals-2026-12-10")
    recorded = {**job["recorded"], "self_reported_result_seen": True}

    assert read_recorded(recorded, fixture["rules"]) == "not_busy"


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({}, SAME_FAILURE_NO_SUCCESS),
        ({"finished_ok": 1, "failed": 5}, UNREMARKABLE),
        ({"same_error": False}, UNREMARKABLE),
        ({"started": 2, "failed": 2}, UNREMARKABLE),
        ({"started": 3, "failed": 3}, SAME_FAILURE_NO_SUCCESS),
    ],
)
def test_same_failure_tripwire_needs_all_three_conditions(
    fixture: dict, change: dict, expected: str
) -> None:
    tally = {**fixture["cases"][0]["starter_tally"], **change}

    assert read_tally(tally, fixture["rules"]) == expected


@pytest.mark.parametrize(
    ("running", "expected"),
    [(8, UNREMARKABLE), (9, RUNNING_OVER_DECLARED)],
)
def test_running_tripwire_fires_only_above_the_factor(
    fixture: dict, running: int, expected: str
) -> None:
    tally = {
        "started": 20,
        "finished_ok": 0,
        "failed": 0,
        "same_error": False,
        "running": running,
        "declared_parallel": 4,
    }

    assert read_tally(tally, fixture["rules"]) == expected


def test_a_case_without_a_tally_is_reported_as_such(fixture: dict) -> None:
    mutated = deepcopy(fixture)
    mutated["cases"][0]["starter_tally"] = None

    result = evaluate(mutated)

    assert result["tally_view"]["incident_readings"]["signin-sweep-2026-12-06"] == "no_tally"


@pytest.mark.parametrize(
    "break_it",
    [
        lambda f: f.update(schema="other"),
        lambda f: f["base_rate"].update(busy_without_outside_result=10_000),
        lambda f: f["cases"][0]["starter_tally"].update(finished_ok=7),
        lambda f: f["cases"][0]["recorded"].update(checkins=-1),
        lambda f: f["cases"][0].update(kind="other"),
        lambda f: f["cases"].append(deepcopy(f["cases"][0])),
        lambda f: f.update(cases=[c for c in f["cases"] if c["kind"] == "incident"]),
    ],
)
def test_inconsistent_fixtures_are_refused(fixture: dict, break_it) -> None:
    break_it(fixture)

    with pytest.raises(ReplayError):
        validate_fixture(fixture)


def test_committed_report_matches_the_fixture(fixture: dict) -> None:
    assert DEFAULT_REPORT.read_text(encoding="utf-8") == render_report(evaluate(fixture))
