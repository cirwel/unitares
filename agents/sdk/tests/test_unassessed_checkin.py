"""A check-in a server records without assessing carries no verdict.

The server shapes below are the ones tests/test_checkin_assessor.py pins for
``UNITARES_CHECKIN_ASSESSOR=none``: the default receipt and the compact reply.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from unitares_sdk import CheckinRecorded
from unitares_sdk._checkin_fields import parse_checkin_result
from unitares_sdk.agent import CycleResult, GovernanceAgent
from unitares_sdk.models import CheckinReplay, CheckinResult
from unitares_sdk.sync_client import SyncGovernanceClient

RECEIPT = {
    "success": True, "tool": "sync_state", "schema": "sync_state.receipt.v1", "assessor": "none",
    "checkpoint": {"checkpoint_id": "c1", "seq": 4, "status": "accepted"},
    "prediction_id": "p1", "warnings": ["confidence not stated"],
}
COMPACT = {
    "success": True, "tool": "sync_state", "assessor": "none", "prediction_id": "p2",
    "checkpoint": {"checkpoint_id": "c2", "seq": 5, "status": "accepted",
                   "assessment": {"assessor": "none", "status": "not_requested", "automatic_replay": False}},
}
REPLAY = {"success": True, "assessor": "none",
          "checkpoint": {"checkpoint_id": "c1", "seq": 4, "status": "accepted", "idempotent_replay": True}}
ASSESSED = {"success": True, "state_summary": {"action": "pause"}, "metrics": {"coherence": 0.4}}


@pytest.mark.parametrize("raw", [RECEIPT, COMPACT])
def test_an_unassessed_check_in_is_a_record_without_a_verdict(raw):
    result = parse_checkin_result(raw)
    assert isinstance(result, CheckinRecorded)
    assert not hasattr(result, "verdict")
    assert (result.checkpoint, result.prediction_id) == (raw["checkpoint"], raw["prediction_id"])
    assert result.warnings == raw.get("warnings")


def test_a_replay_stays_a_replay_and_an_assessment_keeps_its_verdict():
    assert isinstance(parse_checkin_result(REPLAY), CheckinReplay)
    assessed = parse_checkin_result(ASSESSED)
    assert isinstance(assessed, CheckinResult) and assessed.verdict == "pause"


def test_the_sync_client_returns_the_record():
    client = SyncGovernanceClient(transport="rest")
    client.call_tool = lambda name, arguments, **kwargs: RECEIPT
    assert isinstance(client.checkin("work"), CheckinRecorded)


@pytest.mark.asyncio
async def test_the_agent_neither_pauses_nor_reports_an_assessment():
    class Agent(GovernanceAgent):
        async def run_cycle(self, client):
            return CycleResult.simple("work")

    agent = Agent("TestAgent")
    agent.on_after_checkin = AsyncMock()
    agent.on_verdict_pause = AsyncMock()
    client = AsyncMock()
    client.checkin.return_value = parse_checkin_result(RECEIPT)

    await agent._handle_cycle_result(client, CycleResult.simple("work"))

    agent.on_verdict_pause.assert_not_awaited()
    agent.on_after_checkin.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_async_client_returns_the_record():
    import json
    from types import SimpleNamespace

    from unitares_sdk.client import GovernanceClient

    client = GovernanceClient(timeout=5.0, retry_delay=0.01)
    client._session = AsyncMock()
    client._session.call_tool = AsyncMock(
        return_value=SimpleNamespace(content=[SimpleNamespace(text=json.dumps(COMPACT))]),
    )
    assert isinstance(await client.checkin("work"), CheckinRecorded)
