"""A crash after a failed attempt must leave that item actionable."""

import json
import sqlite3

import pytest

from scripts.eval.recovery_pilot import ARMS, interrupt, snapshot, trial

TASK = {"source": "docs/a.md", "revision": "fixture", "links": [f"../{i}.md" for i in range(4)]}
RIGHT = {str(i): f"{i}.md" for i in range(4)}


def test_restart_preserves_only_checked_work(tmp_path):
    path = tmp_path / "capture.db"
    log = interrupt(path, TASK, {**RIGHT, "1": "false claim"}, 3)
    assert log[-1] == ("2", "2.md", True)
    assert snapshot(path, TASK) == {
        "verified": {"0": "0.md", "2": "2.md"}, "open": ["1", "3"], "next": ["1"]
    }
    with pytest.raises(ValueError, match="changed"):
        snapshot(path, {**TASK, "revision": "later"})
    with pytest.raises(ValueError, match="fresh"):
        interrupt(path, TASK, RIGHT, 2)
    assert b"false claim" not in path.read_bytes()


def test_matched_views_and_rework(tmp_path):
    seen = set()

    def successor(message):
        view = json.loads(message.split("\n")[-1])
        baseline = view["handoff_after_first_check"]
        assert baseline == [["0", "0.md", True]]
        seen.add(("checkpoint" in view, "action_log_index_path_passed" in view))
        if "checkpoint" in view:
            assert view["checkpoint"]["open"] == ["2", "3"]
            return {"2": "2.md", "3": "3.md"}
        if "action_log_index_path_passed" in view:
            assert len(view["action_log_index_path_passed"]) == 2
            return {"2": "2.md"}
        return RIGHT

    results = trial(tmp_path / "run", TASK, 0, lambda _: RIGHT, successor)
    assert set(results) == set(ARMS)
    assert len(seen) == 4
    assert results["baseline"]["repeated"] == 2
    assert results["baseline"]["complete"]
    assert not results["baseline"]["exact_open"]
    assert not results["baseline+log"]["complete"]
    assert results["capture"]["exact_open"]
    assert results["capture"]["complete"]
    assert results["capture"]["repeated"] == 0


def test_no_implicit_database_or_invalid_actions(tmp_path):
    path = tmp_path / "missing.db"
    with pytest.raises(sqlite3.OperationalError):
        snapshot(path, TASK)
    assert not path.exists()
    with pytest.raises(ValueError, match="index"):
        interrupt(path, TASK, {"-1": "3.md", **RIGHT}, 2)
    assert not path.exists()


def test_invalid_outputs_are_recorded_without_losing_other_arms(tmp_path):
    assert trial(tmp_path / "excluded", TASK, 0, lambda _: {}, None) == {}
    assert "incomplete predecessor" in (tmp_path / "excluded/trial.jsonl").read_text()
    replies = iter([{**RIGHT, "9": "extra"}, None, RIGHT, RIGHT])
    results = trial(tmp_path / "run", TASK, 0, lambda _: RIGHT, lambda _: next(replies))
    assert [r["complete"] for r in results.values()] == [False, False, True, True]
    events = [json.loads(line) for line in (tmp_path / "run/trial.jsonl").read_text().splitlines()]
    assert events[1]["predecessor"] == RIGHT
    assert [e["arm"] for e in events if "arm" in e] == list(results)
    assert events[3]["scores"]["error"] == "unknown index"
