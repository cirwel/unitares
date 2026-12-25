"""read_tool_outcomes: one agent's host-recorded tool counts, unscored."""

import pytest

from src import runtime_observations as ro


def _row(ts, **details):
    return {"timestamp": ts, "details": details}


@pytest.fixture
def query(monkeypatch):
    seen = {}

    def install(rows):
        async def fake(**kwargs):
            seen.update(kwargs)
            return rows[: kwargs["limit"]]
        monkeypatch.setattr("src.audit_db.query_audit_events_async", fake)
        return seen
    return install


@pytest.mark.asyncio
async def test_totals_and_recent_turns_oldest_first(query):
    seen = query([
        _row("t3", tool_delta=4, tool_error_delta=1, tool_not_executed_delta=0, repeat_failure_delta=1),
        _row("t2", tool_delta=0, tool_error_delta=0, tool_not_executed_delta=0, repeat_failure_delta=0),
        _row("t1", tool_delta=6, tool_error_delta=0, tool_not_executed_delta=0, repeat_failure_delta=0),
    ])
    out = await ro.read_tool_outcomes("a", recent=2)
    assert seen["agent_id"] == "a" and seen["order"] == "desc"
    assert seen["event_type"] == "runtime_observation.tool_outcome_rollup"
    assert (out["turns_recorded"], out["tool_calls"], out["marked_errors"], out["repeated_failures"]) == (3, 10, 1, 1)
    assert [t["ts"] for t in out["recent_turns"]] == ["t2", "t3"]
    assert out["unknown_status"] is None
    assert out["lower_bound"] is False


@pytest.mark.asyncio
async def test_no_record_is_not_zero_tool_calls(query):
    query([])
    out = await ro.read_tool_outcomes("a")
    assert out["turns_recorded"] == 0
    assert out["tool_calls"] is None
    assert out["recent_turns"] == []


@pytest.mark.asyncio
async def test_a_cut_window_says_its_totals_are_minimums(query):
    query([_row(f"t{i}", tool_delta=1) for i in range(5)])
    out = await ro.read_tool_outcomes("a", limit=3)
    assert out["turns_recorded"] == 3
    assert out["lower_bound"] is True


@pytest.mark.parametrize("bad", [True, -1, "4", None])
def test_a_malformed_count_reads_as_not_reported(bad):
    assert ro.tool_outcome_reading({"tool_delta": bad})["tool_calls"] is None


@pytest.mark.asyncio
async def test_a_total_is_unknown_when_any_turn_did_not_report_it(query):
    query([_row("t2", tool_delta=2, tool_unknown_status_delta=0), _row("t1", tool_delta=3)])
    out = await ro.read_tool_outcomes("a")
    assert out["tool_calls"] == 5
    assert out["unknown_status"] is None
