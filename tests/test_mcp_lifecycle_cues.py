"""The lifecycle a hook-free client must follow, as the mounted MCP surface states it.

A client with no host hook or client-specific paragraph learns the lifecycle
only from what the server sends: ``initialize.instructions`` (which some
clients never show the model) and the ``tools/list`` descriptions (which every
client that can call a tool has). These tests pin the cues that MCP-only runs
on 2026-12-30 needed: bind once and reuse the id, claim and release shared
files, and check in at a milestone such as a handoff or a revised belief.
"""

from __future__ import annotations

import pytest

from src.mcp_handlers.middleware.envelope_step import build_experience_envelope
from tests.test_mcp_full_mount import (  # noqa: F401 -- helpers and their autouse fixture
    _hermetic_mcp_env,
    _mounted_mcp_app,
    _open_mcp_session,
)

pytestmark = pytest.mark.usefixtures("first_party_tool_surface")

MILESTONE_CUE = "Call sync_state at milestones (a handoff, a revised belief)"


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/mcp/", "/mcp/full/"])
async def test_mounted_instructions_state_bind_and_milestone_cues(path: str):
    async with _mounted_mcp_app() as app:
        async with _open_mcp_session(app, path) as session:
            init = await session.initialize()

    text = init.instructions or ""
    assert "bind once with start_session(force_new=true)" in text
    assert "pass its client_session_id" in text
    assert MILESTONE_CUE in text
    # The check-in is its own step, met before the tool that grades one.
    assert text.index(MILESTONE_CUE) < text.index("record_result")


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/mcp/", "/mcp/full/"])
async def test_mounted_descriptions_alone_carry_the_lifecycle(path: str):
    """For clients that show tool descriptions but not the instructions."""
    async with _mounted_mcp_app() as app:
        async with _open_mcp_session(app, path) as session:
            listed = await session.list_tools()

    descriptions = {tool.name: tool.description or "" for tool in listed.tools}
    start = descriptions["start_session"]
    assert "force_new=true" in start and "keep client_session_id" in start

    claim = descriptions["file_claim"]
    assert "Claim then release" in claim and "Advisory" in claim

    sync_first_line = descriptions["sync_state"].splitlines()[0]
    assert "milestone check-in (a handoff, a revised belief)" in sync_first_line


def test_post_bind_hint_names_milestones_not_every_step():
    envelope = build_experience_envelope(
        "start_session",
        "start_session",
        {"success": True, "agent_uuid": "00000000-0000-4000-8000-000000000000"},
        {},
    )
    hint = envelope["next_action"]
    assert "at milestones (a handoff, a revised belief)" in hint
    assert "as you work" not in hint
