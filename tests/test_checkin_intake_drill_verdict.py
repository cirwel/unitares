"""The drills' verdict must fail when the ledger disagrees with what was sent."""
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "drills"))
import checkin_intake_drills as drills  # noqa: E402


class _Conn:
    def __init__(self, rows):
        self.rows = rows

    async def fetch(self, *_args):
        return self.rows

    async def close(self):
        pass


def _row(n, agent="a", seq=None):
    return {"agent_id": agent, "seq": seq or n, "report_excerpt": f"drill r report {n}", "assessment": "completed"}


STATUS = {"state": "running", "journal": {"parked": 0}, "forwarder": {"settled": {"delivered": 3}}}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "rows, status, expected",
    [
        ([_row(1), _row(2), _row(3)], STATUS, None),
        ([_row(1), _row(3)], STATUS, "lost"),
        ([_row(1), _row(2), _row(3), _row(4)], STATUS, "never sent"),
        ([_row(1), _row(2), _row(3), _row(3, seq=4)], STATUS, "duplicate"),
        ([_row(1), _row(2, agent="b"), _row(3)], STATUS, "misattributed"),
        ([_row(1, seq=2), _row(2, seq=1), _row(3)], STATUS, "out of order"),
        ([_row(1), _row(2), _row(3)], STATUS | {"journal": {"parked": 1}}, "parked"),
        ([_row(1), _row(2), _row(3)], STATUS | {"forwarder": {"settled": {"refused": 1}}}, "refused"),
        ([_row(1), _row(2), _row(3)], STATUS | {"state": "fenced"}, "fenced"),
    ],
)
async def test_each_kind_of_disagreement_is_reported(monkeypatch, rows, status, expected):
    async def connect(*_args, **_kwargs):
        return _Conn(rows)

    monkeypatch.setattr(drills.asyncpg, "connect", connect)
    load = drills.Load(rig=None, run="r")
    load.sent = [drills.Sent(text=f"drill r report {n}", agent="a", acked=True, ordinal=n, sends=1) for n in (1, 2, 3)]
    problems = (await drills.verdict(load, status))["problems"]
    if expected is None:
        assert problems == []
    else:
        assert any(expected in problem for problem in problems), problems


@pytest.mark.asyncio
@pytest.mark.parametrize("sent, expected", [
    ([drills.Sent(text="drill r report 1", agent="a", sends=9)], "never acknowledged"),
    ([], "nothing was sent"),
])
async def test_a_drill_that_stored_nothing_does_not_pass(monkeypatch, sent, expected):
    async def connect(*_args, **_kwargs):
        return _Conn([])

    monkeypatch.setattr(drills.asyncpg, "connect", connect)
    load = drills.Load(rig=None, run="r")
    load.sent = sent
    assert any(expected in problem for problem in (await drills.verdict(load, STATUS))["problems"])
