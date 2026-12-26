"""store_finding defaults omitted or null discovery_type to note.

The advertised schema marks only summary as required and describes
discovery_type as defaulting to note. Dispatch validation dumps the
Pydantic model, which materializes an omitted Optional field as a present
None. The store parser used to read that with ``.get("discovery_type",
"note")``, so both MCP and REST rejected a schema-following first write
with ``Invalid discovery_type 'none'``.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from tests.helpers import parse_result


def _agent_meta():
    meta = MagicMock()
    meta.status = "active"
    meta.health_status = "healthy"
    meta.total_updates = 5
    meta.label = "TestAgent"
    meta.display_name = "TestAgent"
    meta.structured_id = "test_agent_opus"
    meta.parent_agent_id = None
    meta.spawn_reason = None
    meta.created_at = "2026-01-01T00:00:00"
    meta.paused_at = None
    return meta


@pytest.fixture
def store_env():
    agent_uuid = str(uuid.uuid4())
    mock_server = MagicMock()
    mock_server.agent_metadata = {agent_uuid: _agent_meta()}
    mock_server.monitors = {}
    mock_graph = AsyncMock()
    mock_graph.add_discovery = AsyncMock(return_value=True)
    mock_graph.find_similar = AsyncMock(return_value=[])
    mock_graph.get_discovery = AsyncMock(return_value=None)

    with patch("src.mcp_handlers.context.get_context_agent_id", return_value=agent_uuid), \
         patch("src.mcp_handlers.context.get_context_resolved_agent_id", return_value=agent_uuid), \
         patch("src.mcp_handlers.shared.get_mcp_server", return_value=mock_server), \
         patch("src.mcp_handlers.knowledge.handlers.mcp_server", mock_server), \
         patch("src.mcp_handlers.knowledge.mutation_helpers.mcp_server", mock_server), \
         patch("src.mcp_handlers.knowledge.handlers.get_knowledge_graph", new_callable=AsyncMock, return_value=mock_graph), \
         patch("src.mcp_handlers.knowledge.mutation_helpers.get_knowledge_graph", new_callable=AsyncMock, return_value=mock_graph), \
         patch("src.mcp_handlers.knowledge.handlers.record_ms"), \
         patch("src.mcp_handlers.utils.check_agent_can_operate_async", new_callable=AsyncMock, return_value=None):
        yield agent_uuid, mock_graph


async def _validated_store_finding(arguments):
    from src.mcp_handlers.middleware import DispatchContext
    from src.mcp_handlers.middleware.params_step import resolve_alias, validate_params

    ctx = DispatchContext()
    resolved = await resolve_alias("store_finding", dict(arguments), ctx)
    assert isinstance(resolved, tuple), resolved
    name, resolved_args, ctx = resolved
    validated = await validate_params(name, resolved_args, ctx)
    assert isinstance(validated, tuple), validated
    return validated[1]


def _stored_type(mock_graph):
    mock_graph.add_discovery.assert_awaited()
    return mock_graph.add_discovery.await_args.args[0].type


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        {"summary": "schema-following first write"},
        {"summary": "schema-following first write", "discovery_type": None},
    ],
)
async def test_validated_store_finding_defaults_discovery_type_to_note(
    store_env, arguments
):
    """MCP and REST both dump omitted Optional fields as None before the handler."""
    agent_uuid, mock_graph = store_env
    from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

    validated = await _validated_store_finding({**arguments, "agent_id": agent_uuid})
    assert validated.get("discovery_type") is None

    result = await handle_store_knowledge_graph(validated)
    data = parse_result(result)
    assert data["success"] is True, data
    assert data.get("refused") is not True, data
    assert _stored_type(mock_graph) == "note"


@pytest.mark.asyncio
async def test_validated_store_finding_rejects_invalid_discovery_type(store_env):
    agent_uuid, mock_graph = store_env
    from src.mcp_handlers.knowledge.handlers import handle_store_knowledge_graph

    validated = await _validated_store_finding({
        "summary": "bad type",
        "agent_id": agent_uuid,
        "discovery_type": "not_a_real_type",
    })
    result = await handle_store_knowledge_graph(validated)
    data = parse_result(result)
    assert data["success"] is False
    assert "invalid discovery_type" in data["error"].lower()
    assert "not_a_real_type" in data["error"]
    mock_graph.add_discovery.assert_not_awaited()


async def _mcp_pipeline(agent_uuid, arguments):
    """MCP dispatch with identity bound, matching a session-backed /mcp/ call."""
    from src.mcp_handlers import middleware
    from src.mcp_handlers.context import set_session_context
    from src.mcp_handlers.middleware.identity_step import resolve_identity
    from src.services.tool_dispatch_service import run_tool_dispatch_pipeline

    async def fake_resolve_identity(name, call_arguments, ctx):
        ctx.session_key = "test-session"
        ctx.bound_agent_id = agent_uuid
        ctx.identity_result = {
            "agent_uuid": agent_uuid,
            "created": False,
            "persisted": True,
        }
        ctx.context_token = set_session_context(
            session_key="test-session",
            agent_id=agent_uuid,
        )
        return name, call_arguments, ctx

    steps = [
        fake_resolve_identity if step is resolve_identity else step
        for step in middleware.PRE_DISPATCH_STEPS
    ]
    return await run_tool_dispatch_pipeline(
        name="store_finding",
        arguments={**arguments, "agent_id": agent_uuid},
        pre_steps=steps,
        post_steps=[],
        post_execution_steps=[],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        {"summary": "mcp omitted type"},
        {"summary": "mcp null type", "discovery_type": None},
    ],
)
async def test_mcp_dispatch_store_finding_defaults_discovery_type(store_env, arguments):
    agent_uuid, mock_graph = store_env
    result = await _mcp_pipeline(agent_uuid, arguments)
    data = parse_result(result)
    assert data.get("success") is True, data
    assert data.get("refused") is not True, data
    assert _stored_type(mock_graph) == "note"


@pytest.mark.asyncio
async def test_mcp_dispatch_store_finding_rejects_invalid_discovery_type(store_env):
    agent_uuid, mock_graph = store_env
    result = await _mcp_pipeline(agent_uuid, {
        "summary": "bad type",
        "discovery_type": "not_a_real_type",
    })
    data = parse_result(result)
    assert data.get("success") is False, data
    assert "invalid discovery_type" in str(data.get("error", "")).lower()
    mock_graph.add_discovery.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "arguments",
    [
        {"summary": "rest omitted type"},
        {"summary": "rest null type", "discovery_type": None},
    ],
)
async def test_rest_dispatch_store_finding_defaults_discovery_type(store_env, arguments):
    agent_uuid, mock_graph = store_env
    from src.services.http_dispatch_fallback import execute_http_dispatch_fallback

    result = await execute_http_dispatch_fallback(
        "store_finding",
        {**arguments, "agent_id": agent_uuid},
    )
    data = parse_result(result) if not isinstance(result, dict) else result
    assert data.get("success") is True, data
    assert data.get("refused") is not True, data
    assert _stored_type(mock_graph) == "note"


@pytest.mark.asyncio
async def test_rest_dispatch_store_finding_rejects_invalid_discovery_type(store_env):
    agent_uuid, mock_graph = store_env
    from src.services.http_dispatch_fallback import execute_http_dispatch_fallback

    result = await execute_http_dispatch_fallback(
        "store_finding",
        {
            "summary": "bad type",
            "agent_id": agent_uuid,
            "discovery_type": "not_a_real_type",
        },
    )
    data = parse_result(result) if not isinstance(result, dict) else result
    assert data.get("success") is False, data
    assert "invalid discovery_type" in str(data.get("error", "")).lower()
    mock_graph.add_discovery.assert_not_awaited()
