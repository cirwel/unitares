"""
Comprehensive tests for dialectic MCP handlers (src/mcp_handlers/dialectic.py).

Tests the 6 key handler functions:
1. handle_request_dialectic_review - Create dialectic session
2. handle_submit_thesis - Submit thesis in session
3. handle_submit_antithesis - Submit antithesis
4. handle_submit_synthesis - Submit synthesis
5. handle_list_dialectic_sessions - List all sessions
6. handle_get_dialectic_session - Get session by ID or agent

Each handler is tested for: happy path, missing required args, error/exception handling.

All database and external calls are mocked - no PostgreSQL required.
"""

import pytest
import asyncio
import json
import sys
from pathlib import Path
from unittest.mock import patch, MagicMock, AsyncMock
from types import SimpleNamespace
from datetime import datetime, timedelta, timezone

# Ensure project root is on sys.path
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from src.dialectic_protocol import (
    DialecticSession,
    DialecticMessage,
    DialecticPhase,
    Resolution,
)
from mcp.types import TextContent


# ============================================================================
# Helpers
# ============================================================================

from tests.helpers import parse_result


@pytest.fixture(autouse=True)
def _synthesis_caller_bound_as_named_agent():
    """These tests exercise synthesis behavior, not caller binding.

    A synthesis requires a caller bound as the identity it submits for
    (``dialectic/auth.py`` ``caller_is_bound_as``); that requirement is tested in
    ``tests/test_dialectic_synthesis_bound_caller.py``.
    """
    with patch("src.mcp_handlers.dialectic.auth.caller_is_bound_as", return_value=True):
        yield


@pytest.fixture(autouse=True)
def _authoritative_pause_binding():
    """Keep handler tests at the durable pause-generation boundary.

    The production path now reads both PostgreSQL status copies instead of
    trusting the in-memory metadata fixture.  These unit tests mock every
    other persistence seam, so give them the matching authoritative binding;
    disagreement and missing-identity behavior is covered separately.
    """
    with patch(
        "src.agent_storage.read_authoritative_pause_binding",
        new=AsyncMock(
            return_value={
                "pause_effect_required": True,
                "pause_token": "pause-test",
                "status": "paused",
            }
        ),
    ):
        yield


def _make_mock_server(agents=None):
    """Create a mock mcp_server with agent_metadata."""
    mock = MagicMock()
    mock.agent_metadata = agents or {}
    mock.monitors = {}
    mock.load_metadata = MagicMock()
    mock.load_metadata_async = AsyncMock()
    mock.project_root = str(project_root)
    return mock


def _make_agent_meta(status="active", label="Test", api_key="key123"):
    """Create a SimpleNamespace mimicking agent metadata."""
    return SimpleNamespace(
        status=status,
        label=label,
        api_key=api_key,
        last_update=datetime.now().isoformat(),
        paused_at=None,
        structured_id=None,
    )


def _make_session(paused_id="agent-paused", reviewer_id="agent-reviewer",
                  phase=DialecticPhase.THESIS, session_type="recovery"):
    """Create a DialecticSession for testing."""
    session = DialecticSession(
        paused_agent_id=paused_id,
        reviewer_agent_id=reviewer_id,
        session_type=session_type,
        paused_agent_state={
            "pause_effect_required": True,
            "pause_token": "pause-test",
        },
    )
    session.phase = phase
    return session


# Common patch targets (module-level references in dialectic.py)
DIALECTIC = "src.mcp_handlers.dialectic.handlers"

_DIALECTIC_SUBMODULES = {
    "mcp_server": ("phase_submission", "resolution_helpers", "llm_assisted", "actionability", "handlers"),
    "load_session": ("phase_submission", "resolution_helpers", "llm_assisted"),
    "load_session_as_dict": ("phase_submission", "llm_assisted"),
    "save_session": ("phase_submission", "resolution_helpers"),
    "select_reviewer": ("phase_submission", "resolution_helpers"),
    "require_registered_agent": ("phase_submission", "llm_assisted"),
    "resolve_agent_uuid": ("phase_submission", "llm_assisted"),
    "pg_create_session": ("phase_submission", "llm_assisted"),
    "pg_mark_awaiting_facilitation": ("phase_submission", "resolution_helpers"),
    "pg_get_resolution_effect": ("resolution_helpers", "handlers"),
    "emit_reviewer_abstained": ("phase_submission", "resolution_helpers", "llm_assisted"),
    "discard_receipt_unless_written": ("resolution_helpers", "llm_assisted"),
    "record_resolution_outcome": ("resolution_helpers", "llm_assisted"),
    "_resolve_dialectic_agent_id": ("phase_submission", "llm_assisted"),
    "_emit_dialectic_event": ("phase_submission", "resolution_helpers", "llm_assisted"),
    "_emit_phase_changed": ("phase_submission", "resolution_helpers"),
    "_set_awaiting_facilitation": ("phase_submission", "resolution_helpers", "llm_assisted"),
    "_commit_terminal_resolution": ("phase_submission", "resolution_helpers", "llm_assisted"),
    "_commit_converged_resolution": ("resolution_helpers", "llm_assisted"),
    "_apply_durable_resolution_effect": ("resolution_helpers", "llm_assisted"),
    "_run_synthetic_review": ("phase_submission",),
    "beam_create_session": ("phase_submission",),
    "check_reviewer_stuck": ("phase_submission", "resolution_helpers"),
    "get_session_lock": ("phase_submission",),
    "is_agent_in_active_session": ("phase_submission",),
    "list_all_sessions": ("phase_submission",),
    "pg_get_all_sessions_by_agent": ("phase_submission",),
    "_record_operator_resolution_telemetry": ("resolution_helpers",),
    "_reviewer_reassignment_actor": ("resolution_helpers", "phase_submission"),
    "agent_pause_is_live": ("resolution_helpers",),
    "beam_resolve": ("resolution_helpers",),
    "emit_participant_abstained": ("resolution_helpers",),
    "execute_resolution": ("resolution_helpers",),
    "pg_acknowledge_resolution_effect": ("resolution_helpers",),
    "pg_add_message": ("resolution_helpers",),
    "pg_claim_resolution_effect": ("resolution_helpers",),
    "pg_complete_resolution_effect": ("resolution_helpers",),
    "pg_fail_resolution_effect": ("resolution_helpers",),
    "pg_quarantine_resolution_effect": ("resolution_helpers",),
    "pg_resolve_session": ("resolution_helpers",),
    "pg_update_awaiting_facilitation": ("resolution_helpers",),
    "update_calibration_from_dialectic": ("resolution_helpers",),
    "update_calibration_from_dialectic_disagreement": ("resolution_helpers",),
    "handle_llm_assisted_dialectic": ("handlers",),
    "pg_update_phase": ("handlers",),
    "pg_update_reviewer": ("handlers",),
    "beam_update_reviewer": ("handlers",),
}


class _MultiPatch:
    """Apply the same mock across every dialectic submodule that binds a symbol."""

    def __init__(self, targets, *args, **kwargs):
        self._targets = targets
        self._args = args
        self._kwargs = kwargs
        self._patches = []

    def __enter__(self):
        first, *rest = self._targets
        p0 = patch(first, *self._args, **self._kwargs)
        mock = p0.__enter__()
        self._patches = [p0]
        try:
            for target in rest:
                pt = patch(target, new=mock)
                pt.__enter__()
                self._patches.append(pt)
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return mock

    def __exit__(self, *exc):
        for p in reversed(self._patches):
            p.__exit__(*exc)
        self._patches.clear()

    def start(self):
        return self.__enter__()

    def stop(self):
        self.__exit__(None, None, None)


def _patch_dialectic(symbol, *args, **kwargs):
    submods = _DIALECTIC_SUBMODULES[symbol]
    targets = tuple(f"src.mcp_handlers.dialectic.{submod}.{symbol}" for submod in submods)
    if len(targets) == 1:
        return patch(targets[0], *args, **kwargs)
    return _MultiPatch(targets, *args, **kwargs)


async def _successful_message_append(
    *_args,
    detail=None,
    expected_transcript_revision=0,
    **_kwargs,
):
    """Model the DB append contract, including its returned frontier."""
    if detail is not None:
        detail["transcript_revision"] = expected_transcript_revision + 1
        detail["written"] = True
    return 1


def _effect_resolution():
    return Resolution(
        action="resume",
        conditions=["observe"],
        root_cause="reviewed",
        reasoning="independent agreement",
        signature_a="",
        signature_b="",
        timestamp=datetime.now(timezone.utc).isoformat(),
        signature_version=3,
    )


# ============================================================================
# Fixtures
# ============================================================================

@pytest.fixture
def mock_server():
    """Provide a mock mcp_server patched into dialectic module and shared."""
    server = _make_mock_server({
        "agent-paused": _make_agent_meta(status="paused"),
        "agent-reviewer": _make_agent_meta(status="active"),
        "agent-active": _make_agent_meta(status="active"),
        "agent-waiting": _make_agent_meta(status="waiting_input"),
        "agent-mediator": _make_agent_meta(status="active"),  # Third-party synthesizer
    })
    with _patch_dialectic("mcp_server", server), \
         patch("src.mcp_handlers.shared.get_mcp_server", return_value=server):
        yield server


@pytest.fixture
def mock_require_registered():
    """Mock require_registered_agent to return a known agent_id."""
    def _factory(agent_id="agent-paused", error=None):
        return _patch_dialectic("require_registered_agent",
            return_value=(agent_id, error),
        )
    return _factory


@pytest.fixture
def mock_verify_ownership():
    """Mock verify_agent_ownership to return True.

    This is imported locally inside handle_request_dialectic_review,
    so we patch it at the source location.
    """
    return patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=True)


@pytest.fixture
def mock_pg_create():
    """Mock pg_create_session."""
    return _patch_dialectic("pg_create_session", new_callable=AsyncMock)


@pytest.fixture
def mock_pg_add_message():
    """Mock pg_add_message."""
    return _patch_dialectic("pg_add_message",
        new=AsyncMock(side_effect=_successful_message_append),
    )


@pytest.fixture
def mock_pg_update_phase():
    """Mock pg_update_phase."""
    return _patch_dialectic("pg_update_phase", new_callable=AsyncMock)


@pytest.fixture
def mock_pg_update_reviewer():
    """Mock pg_update_reviewer."""
    return _patch_dialectic("pg_update_reviewer", new_callable=AsyncMock)


@pytest.fixture
def mock_pg_resolve_session():
    """Mock pg_resolve_session."""
    return _patch_dialectic("pg_resolve_session", new_callable=AsyncMock)


@pytest.fixture
def mock_is_in_session():
    """Mock is_agent_in_active_session to return False."""
    return _patch_dialectic("is_agent_in_active_session",
        new_callable=AsyncMock,
        return_value=False,
    )


@pytest.fixture
def mock_save_session():
    """Mock save_session."""
    return _patch_dialectic("save_session", new_callable=AsyncMock)


@pytest.fixture
def mock_load_session():
    """Mock load_session."""
    return _patch_dialectic("load_session", new_callable=AsyncMock)


@pytest.fixture
def mock_select_reviewer():
    """Mock select_reviewer used by auto reviewer mode."""
    return _patch_dialectic("select_reviewer",
        new_callable=AsyncMock,
        return_value=None,
    )


@pytest.fixture
def mock_context_agent_bound():
    """Bound-context variant: handle_get_dialectic_session now suppresses
    check_timeout for UNBOUND callers (PR #611 — the janitorial sweep is
    a write behind a pre_onboard read), so tests exercising the timeout/
    reassignment paths must simulate a bound caller."""
    return patch(
        "src.mcp_handlers.context.get_context_agent_id",
        return_value="test-bound-agent",
    )


@pytest.fixture
def mock_context_agent():
    """Mock get_context_agent_id used by success_response and error_response.

    This is imported locally from src.mcp_handlers.context in many places,
    so we patch it at its canonical location.
    """
    return patch(
        "src.mcp_handlers.context.get_context_agent_id",
        return_value=None,
    )


@pytest.fixture(autouse=True)
def clear_active_sessions():
    """Clear ACTIVE_SESSIONS between tests to prevent leakage."""
    from src.mcp_handlers.dialectic.session import ACTIVE_SESSIONS
    ACTIVE_SESSIONS.clear()
    yield
    ACTIVE_SESSIONS.clear()


class TestPauseGenerationBinding:
    @pytest.mark.asyncio
    async def test_durable_pause_wins_over_stale_active_cache(self):
        from src.mcp_handlers.dialectic.handlers import _bind_pause_token

        server = _make_mock_server({
            "agent-paused": _make_agent_meta(status="active")
        })
        with _patch_dialectic("mcp_server", server), patch(
            "src.agent_storage.read_authoritative_pause_binding",
            new=AsyncMock(return_value={
                "pause_effect_required": True,
                "pause_token": "pause-db",
                "status": "paused",
            }),
        ):
            bound = await _bind_pause_token({"evidence": True}, "agent-paused")

        assert bound["pause_effect_required"] is True
        assert bound["pause_token"] == "pause-db"

    @pytest.mark.asyncio
    async def test_cache_only_pause_fails_closed_instead_of_minting_no_op(self):
        from src.mcp_handlers.dialectic.handlers import _bind_pause_token

        meta = _make_agent_meta(status="paused")
        meta.paused_at = "pause-cache"
        server = _make_mock_server({"agent-paused": meta})
        with _patch_dialectic("mcp_server", server), patch(
            "src.agent_storage.read_authoritative_pause_binding",
            new=AsyncMock(return_value={
                "pause_effect_required": False,
                "pause_token": None,
                "status": "active",
            }),
        ):
            with pytest.raises(RuntimeError, match="absent from durable status"):
                await _bind_pause_token({}, "agent-paused")

    @pytest.mark.asyncio
    async def test_different_cache_and_durable_generations_fail_closed(self):
        from src.mcp_handlers.dialectic.handlers import _bind_pause_token

        meta = _make_agent_meta(status="paused")
        meta.paused_at = "pause-cache"
        server = _make_mock_server({"agent-paused": meta})
        with _patch_dialectic("mcp_server", server), patch(
            "src.agent_storage.read_authoritative_pause_binding",
            new=AsyncMock(return_value={
                "pause_effect_required": True,
                "pause_token": "pause-db",
                "status": "paused",
            }),
        ):
            with pytest.raises(RuntimeError, match="different pause generations"):
                await _bind_pause_token({}, "agent-paused")

    @pytest.mark.asyncio
    async def test_tokenless_paused_cache_binds_repaired_durable_generation(self):
        from src.mcp_handlers.dialectic.handlers import _bind_pause_token

        meta = _make_agent_meta(status="paused")
        meta.paused_at = None
        server = _make_mock_server({"agent-paused": meta})
        with _patch_dialectic("mcp_server", server), patch(
            "src.agent_storage.read_authoritative_pause_binding",
            new=AsyncMock(return_value={
                "pause_effect_required": True,
                "pause_token": "pause-repaired",
                "status": "paused",
            }),
        ):
            bound = await _bind_pause_token({}, "agent-paused")

        assert bound["pause_effect_required"] is True
        assert bound["pause_token"] == "pause-repaired"
        assert meta.paused_at is None


# ============================================================================
# 1. handle_request_dialectic_review
# ============================================================================

class TestHandleRequestDialecticReview:
    """Tests for handle_request_dialectic_review handler."""

    @pytest.mark.asyncio
    async def test_happy_path_self_review(
        self, mock_server, mock_require_registered, mock_verify_ownership,
        mock_pg_create, mock_is_in_session, mock_context_agent,
    ):
        """Self-review mode creates session with reviewer = paused agent."""
        from src.mcp_handlers.dialectic.handlers import handle_request_dialectic_review

        with mock_require_registered("agent-paused"), mock_verify_ownership, \
             mock_pg_create as pg_create, mock_is_in_session, mock_context_agent:
            result = await handle_request_dialectic_review({
                "agent_id": "agent-paused",
                "_agent_uuid": "agent-paused",
                "reason": "Test recovery",
                "reviewer_mode": "self",
            })

        data = parse_result(result)
        assert data["success"] is True
        assert data["paused_agent_id"] == "agent-paused"
        assert data["reviewer_agent_id"] == "agent-paused"
        assert data["phase"] == "thesis"
        assert data["session_type"] == "review"
        assert "session_id" in data
        pg_create.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_auto_mode_no_reviewer_leaves_slot_open(
        self, mock_server, mock_require_registered, mock_verify_ownership,
        mock_pg_create, mock_is_in_session, mock_context_agent, mock_select_reviewer,
    ):
        """Auto mode with no eligible reviewer leaves the slot OPEN (not self-review).

        Regression guard: previously this self-assigned the paused agent as its own
        reviewer, which occupied the slot and blocked any later summoned/first-
        responder reviewer (the first-responder guard requires reviewer_agent_id
        is None). The slot must stay claimable, but opening it before a thesis
        exists is not yet a human-facilitation request.
        """
        from src.mcp_handlers.dialectic.handlers import handle_request_dialectic_review
        from src.mcp_handlers.dialectic.session import ACTIVE_SESSIONS

        with mock_require_registered("agent-paused"), mock_verify_ownership, \
             mock_pg_create as pg_create, mock_is_in_session, mock_context_agent, \
             mock_select_reviewer, \
             _patch_dialectic("pg_update_awaiting_facilitation",
                   new_callable=AsyncMock) as update_awaiting, \
             _patch_dialectic("_emit_dialectic_event",
                   new_callable=AsyncMock) as emit:
            result = await handle_request_dialectic_review({
                "agent_id": "agent-paused",
                "_agent_uuid": "agent-paused",
                "reason": "High risk score",
                "reviewer_mode": "auto",
            })

        data = parse_result(result)
        assert data["success"] is True
        # Slot left open so a summoned/first-responder reviewer can claim it.
        assert data["reviewer_agent_id"] is None
        assert data["awaiting_reviewer"] is True
        assert "self-review" not in data["note"].lower()
        # Default (synthetic reviewer ON): the note guides the agent to submit a
        # thesis, which auto-completes via the synthetic reviewer. The slot is
        # still left open at request time so a peer can claim it first.
        assert "thesis" in data["note"].lower()
        # Persisted with a NULL reviewer (not the paused agent).
        assert pg_create.await_args.kwargs["reviewer_agent_id"] is None
        # The reviewer is summoned only after thesis submission. Do not page a
        # human or poison the facilitation metric before that attempt occurs.
        session = ACTIVE_SESSIONS[data["session_id"]]
        assert session.awaiting_facilitation is False
        update_awaiting.assert_not_awaited()
        assert [call.args[0] for call in emit.await_args_list] == ["dialectic_opened"]

    @pytest.mark.asyncio
    async def test_unknown_beam_create_never_opens_a_second_writer(
        self, mock_server, mock_require_registered, mock_verify_ownership,
        mock_pg_create, mock_is_in_session, mock_context_agent,
    ):
        from src.mcp_handlers.dialectic.handlers import handle_request_dialectic_review

        async def unknown_create(*_args, detail=None, **_kwargs):
            detail["commit_unknown"] = True
            return None

        with mock_require_registered("agent-paused"), mock_verify_ownership, \
             mock_pg_create as pg_create, mock_is_in_session, mock_context_agent, \
             _patch_dialectic("beam_create_session", new=unknown_create):
            result = await handle_request_dialectic_review({
                "agent_id": "agent-paused",
                "_agent_uuid": "agent-paused",
                "reason": "Test recovery",
                "reviewer_mode": "self",
            })

        data = parse_result(result)
        assert data["success"] is False
        assert data["error_code"] == "DIALECTIC_SESSION_CREATE_COMMIT_UNKNOWN"
        assert data["commit_unknown"] is True
        assert data["session_id"]
        pg_create.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_explicit_self_review_still_self_assigns(
        self, mock_server, mock_require_registered, mock_verify_ownership,
        mock_pg_create, mock_is_in_session, mock_context_agent, mock_select_reviewer,
    ):
        """reviewer_mode='self' remains the deliberate solo escape hatch.

        Even with no eligible auto reviewer, an explicit self request must still
        bind the paused agent as reviewer (the auto path no longer does this
        silently, but the explicit opt-in is preserved)."""
        from src.mcp_handlers.dialectic.handlers import handle_request_dialectic_review

        with mock_require_registered("agent-paused"), mock_verify_ownership, \
             mock_pg_create, mock_is_in_session, mock_context_agent, mock_select_reviewer:
            result = await handle_request_dialectic_review({
                "agent_id": "agent-paused",
                "_agent_uuid": "agent-paused",
                "reason": "Solo recovery",
                "reviewer_mode": "self",
            })

        data = parse_result(result)
        assert data["success"] is True
        assert data["reviewer_agent_id"] == "agent-paused"
        assert data["awaiting_reviewer"] is False

    @pytest.mark.asyncio
    async def test_agent_not_registered(self, mock_server, mock_context_agent):
        """Returns error when agent is not registered."""
        from src.mcp_handlers.dialectic.handlers import handle_request_dialectic_review
        from src.mcp_handlers.utils import error_response

        err = error_response("Agent not registered")
        with _patch_dialectic("require_registered_agent", return_value=(None, err)), \
             mock_context_agent:
            result = await handle_request_dialectic_review({
                "agent_id": "unknown-agent",
            })

        data = parse_result(result)
        assert data["success"] is False

    @pytest.mark.asyncio
    async def test_agent_not_found_in_metadata(
        self, mock_server, mock_require_registered, mock_verify_ownership,
        mock_context_agent,
    ):
        """Returns error when agent passes registration but not in metadata."""
        from src.mcp_handlers.dialectic.handlers import handle_request_dialectic_review

        # Use an agent_id that is not in mock_server.agent_metadata
        with mock_require_registered("agent-nonexistent"), mock_verify_ownership, \
             mock_context_agent:
            result = await handle_request_dialectic_review({
                "agent_id": "agent-nonexistent",
                "_agent_uuid": "agent-nonexistent",
            })

        data = parse_result(result)
        assert data["success"] is False
        assert "not found" in data["error"].lower()

    @pytest.mark.asyncio
    async def test_ownership_verification_fails(
        self, mock_server, mock_require_registered, mock_context_agent,
    ):
        """Returns auth error when ownership verification fails."""
        from src.mcp_handlers.dialectic.handlers import handle_request_dialectic_review

        with mock_require_registered("agent-paused"), \
             patch("src.mcp_handlers.utils.verify_agent_ownership", return_value=False), \
             mock_context_agent:
            result = await handle_request_dialectic_review({
                "agent_id": "agent-paused",
                "_agent_uuid": "agent-paused",
            })

        data = parse_result(result)
        assert data["success"] is False
        assert "auth" in data.get("error_code", "").lower() or "auth" in data.get("error", "").lower()

    @pytest.mark.asyncio
    async def test_agent_waiting_input_skipped(
        self, mock_server, mock_require_registered, mock_verify_ownership,
        mock_context_agent,
    ):
        """Agent in waiting_input status is skipped (not stuck)."""
        from src.mcp_handlers.dialectic.handlers import handle_request_dialectic_review

        with mock_require_registered("agent-waiting"), mock_verify_ownership, \
             mock_context_agent:
            result = await handle_request_dialectic_review({
                "agent_id": "agent-waiting",
                "_agent_uuid": "agent-waiting",
            })

        data = parse_result(result)
        assert data["success"] is True
        assert data.get("skipped") is True
        assert "waiting_input" in data.get("reason", "")
        assert "agent(action='resume')" in data["recommendation"]

    @pytest.mark.asyncio
    async def test_duplicate_session_prevented(
        self, mock_server, mock_require_registered, mock_verify_ownership,
        mock_context_agent,
    ):
        """Returns error if agent already has an active session."""
        from src.mcp_handlers.dialectic.handlers import handle_request_dialectic_review

        with mock_require_registered("agent-paused"), mock_verify_ownership, \
             _patch_dialectic("is_agent_in_active_session",
                   new_callable=AsyncMock, return_value=True), \
             mock_context_agent:
            result = await handle_request_dialectic_review({
                "agent_id": "agent-paused",
                "_agent_uuid": "agent-paused",
            })

        data = parse_result(result)
        assert data["success"] is False
        assert data.get("error_code") == "SESSION_EXISTS"
        assert "..." not in data["recovery"]["action"]
        from src.mcp_handlers.schemas.dialectic import DialecticParams
        from src.mcp_handlers.dialectic.handlers import handle_get_dialectic_session

        recovery_args = DialecticParams.model_validate(
            data["recovery"]["arguments"]
        ).model_dump()
        assert recovery_args["agent_id"] == "agent-paused"
        assert recovery_args["fields"] == "compact"
        with _patch_dialectic("pg_get_all_sessions_by_agent", new=AsyncMock(
            return_value=[{
                "session_id": "existing-pg-session", "phase": "synthesis",
                "paused_agent_id": "agent-paused", "paused_agent_state": {},
                "messages": [{"message_type": "thesis", "reasoning": "Original brief."}],
            }]
        )), mock_context_agent:
            recovered = parse_result(await handle_get_dialectic_session(recovery_args))
        assert recovered["success"] is True
        assert recovered["fields"] == "compact"
        assert "transcript" not in recovered
        assert "messages" not in recovered
        assert recovered["message_count"] == 1
        assert data["recovery"]["related_tools"] == ["dialectic"]

    @pytest.mark.asyncio
    async def test_pg_create_failure(
        self, mock_server, mock_require_registered, mock_verify_ownership,
        mock_is_in_session, mock_context_agent,
    ):
        """Returns error when PostgreSQL session create fails."""
        from src.mcp_handlers.dialectic.handlers import handle_request_dialectic_review

        with mock_require_registered("agent-paused"), mock_verify_ownership, \
             mock_is_in_session, \
             _patch_dialectic("pg_create_session",
                   new_callable=AsyncMock,
                   side_effect=Exception("DB connection lost")), \
             mock_context_agent:
            result = await handle_request_dialectic_review({
                "agent_id": "agent-paused",
                "_agent_uuid": "agent-paused",
                "reviewer_mode": "self",
            })

        data = parse_result(result)
        assert data["success"] is False
        assert "DB_WRITE_FAILED" in data.get("error_code", "")

    @pytest.mark.asyncio
    async def test_llm_reviewer_mode_delegates(
        self, mock_server, mock_require_registered, mock_verify_ownership,
        mock_is_in_session, mock_context_agent,
    ):
        """reviewer_mode='llm' delegates to handle_llm_assisted_dialectic."""
        from src.mcp_handlers.dialectic.handlers import handle_request_dialectic_review

        mock_llm_handler = AsyncMock(return_value=[TextContent(
            type="text", text=json.dumps({"success": True, "message": "LLM dialectic done"})
        )])

        with mock_require_registered("agent-paused"), mock_verify_ownership, \
             mock_is_in_session, mock_context_agent, \
             _patch_dialectic("handle_llm_assisted_dialectic", mock_llm_handler):
            result = await handle_request_dialectic_review({
                "agent_id": "agent-paused",
                "_agent_uuid": "agent-paused",
                "reason": "Test",
                "reviewer_mode": "llm",
            })

        mock_llm_handler.assert_awaited_once()
        data = parse_result(result)
        assert data["success"] is True

    @pytest.mark.asyncio
    async def test_custom_session_type_and_topic(
        self, mock_server, mock_require_registered, mock_verify_ownership,
        mock_pg_create, mock_is_in_session, mock_context_agent,
    ):
        """Custom session_type, topic, and discovery_id are passed through."""
        from src.mcp_handlers.dialectic.handlers import handle_request_dialectic_review

        with mock_require_registered("agent-paused"), mock_verify_ownership, \
             mock_pg_create as pg_create, mock_is_in_session, mock_context_agent:
            result = await handle_request_dialectic_review({
                "agent_id": "agent-paused",
                "_agent_uuid": "agent-paused",
                "session_type": "dispute",
                "topic": "Knowledge graph accuracy",
                "discovery_id": "disc-123",
                "reviewer_mode": "self",
            })

        data = parse_result(result)
        assert data["success"] is True
        assert data["session_type"] == "dispute"
        # Verify pg_create was called with correct kwargs
        call_kwargs = pg_create.call_args.kwargs
        assert call_kwargs["session_type"] == "dispute"
        assert call_kwargs["topic"] == "Knowledge graph accuracy"
        assert call_kwargs["discovery_id"] == "disc-123"

    @pytest.mark.asyncio
    async def test_request_persists_decision_time_evidence_not_bare_ode_state(
        self, mock_server, mock_require_registered, mock_verify_ownership,
        mock_pg_create, mock_is_in_session, mock_context_agent,
    ):
        """The reviewer gets the actual policy bundle, not state.to_dict()."""
        from src.mcp_handlers.dialectic.handlers import handle_request_dialectic_review

        mock_server.monitors["agent-paused"] = SimpleNamespace(
            state=SimpleNamespace(
                to_dict=lambda: {"E": 9.9, "diagnostic_only": True}
            ),
            _last_governance_result={
                "timestamp": "2026-08-11T20:00:00Z",
                "metrics": {
                    "E": 0.31,
                    "I": 0.82,
                    "S": 0.74,
                    "V": -0.51,
                    "primary_eisv_source": "behavioral",
                    "ode": {"E": 0.7, "I": 0.7, "S": 0.1, "V": 0.0},
                },
                "policy_evaluation": {
                    "action": "pause",
                    "inputs": {
                        "risk_score": 0.81,
                        "verdict": "high-risk",
                        "verdict_source": "behavioral",
                    },
                },
                "enforcement": {"requested": True},
            },
        )

        with mock_require_registered("agent-paused"), mock_verify_ownership, \
             mock_pg_create as pg_create, mock_is_in_session, mock_context_agent:
            result = await handle_request_dialectic_review({
                "agent_id": "agent-paused",
                "_agent_uuid": "agent-paused",
                "reason": "Review the pause",
                "reviewer_mode": "self",
            })

        assert parse_result(result)["success"] is True
        evidence = pg_create.await_args.kwargs["paused_agent_state"]
        assert evidence["evidence_status"] == "available"
        assert evidence["measurement"]["primary"]["source"] == "behavioral"
        assert evidence["policy_evaluation"]["action"] == "pause"
        assert evidence["policy_evaluation"]["inputs"]["risk_score"] == 0.81
        assert evidence.get("diagnostic_only") is None


# ============================================================================
# 2. handle_submit_thesis
# ============================================================================

class TestHandleSubmitThesis:
    """Tests for handle_submit_thesis handler."""

    @pytest.mark.asyncio
    async def test_happy_path(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_context_agent,
    ):
        """Successful thesis submission advances phase to antithesis."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_thesis, ACTIVE_SESSIONS

        session = _make_session(phase=DialecticPhase.THESIS)
        ACTIVE_SESSIONS[session.session_id] = session

        with mock_pg_add_message, mock_pg_update_phase, mock_save_session, \
             mock_context_agent:
            result = await handle_submit_thesis({
                "session_id": session.session_id,
                "agent_id": "agent-paused",
                "root_cause": "Complexity spike",
                "proposed_conditions": ["Lower threshold"],
                "reasoning": "Task was too complex",
                "api_key": "key123",
            })

        data = parse_result(result)
        assert data["success"] is True
        assert "next_step" in data
        assert session.phase == DialecticPhase.ANTITHESIS

    @pytest.mark.asyncio
    async def test_missing_session_id(self, mock_context_agent):
        """Returns error when session_id is missing."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_thesis

        with mock_context_agent:
            result = await handle_submit_thesis({
                "agent_id": "agent-paused",
            })

        data = parse_result(result)
        assert data["success"] is False
        assert "required" in data["error"].lower()

    @pytest.mark.legacy_identity_defaults
    @pytest.mark.asyncio
    async def test_missing_agent_id_no_bound(self, mock_context_agent):
        """Returns error when agent_id is missing and no bound identity."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_thesis

        with mock_context_agent, \
             patch("src.mcp_handlers.identity.shared.get_bound_agent_id", return_value=None):
            result = await handle_submit_thesis({
                "session_id": "some-session",
            })

        data = parse_result(result)
        assert data["success"] is False

    @pytest.mark.asyncio
    async def test_session_not_found(self, mock_server, mock_load_session, mock_context_agent):
        """Returns error when session does not exist."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_thesis

        with mock_server, _patch_dialectic("load_session", new_callable=AsyncMock, return_value=None), \
             mock_context_agent:
            result = await handle_submit_thesis({
                "session_id": "nonexistent-session",
                "agent_id": "agent-paused",
            })

        data = parse_result(result)
        assert data["success"] is False
        assert "not found" in data["error"].lower()

    @pytest.mark.asyncio
    async def test_wrong_agent_submits_thesis(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_context_agent,
    ):
        """Thesis from non-paused agent fails (DialecticSession rejects it)."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_thesis, ACTIVE_SESSIONS

        session = _make_session(phase=DialecticPhase.THESIS)
        ACTIVE_SESSIONS[session.session_id] = session

        with mock_pg_add_message, mock_pg_update_phase, mock_save_session, \
             mock_context_agent:
            result = await handle_submit_thesis({
                "session_id": session.session_id,
                "agent_id": "agent-reviewer",  # Wrong agent
                "root_cause": "Something",
                "api_key": "key",
            })

        data = parse_result(result)
        # DialecticSession.submit_thesis returns {"success": False, "error": "Only paused agent can submit thesis"}
        assert data["success"] is False

    @pytest.mark.asyncio
    async def test_thesis_wrong_phase(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_context_agent,
    ):
        """Thesis in wrong phase fails."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_thesis, ACTIVE_SESSIONS

        session = _make_session(phase=DialecticPhase.ANTITHESIS)
        ACTIVE_SESSIONS[session.session_id] = session

        with mock_pg_add_message, mock_pg_update_phase, mock_save_session, \
             mock_context_agent:
            result = await handle_submit_thesis({
                "session_id": session.session_id,
                "agent_id": "agent-paused",
                "root_cause": "Something",
                "api_key": "key",
            })

        data = parse_result(result)
        assert data["success"] is False
        assert "phase" in data.get("error", "").lower()

    @pytest.mark.asyncio
    async def test_thesis_loads_from_disk_on_miss(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_context_agent,
    ):
        """Session not in memory is loaded from disk."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_thesis, ACTIVE_SESSIONS

        session = _make_session(phase=DialecticPhase.THESIS)

        with _patch_dialectic("load_session", new_callable=AsyncMock,
                   return_value=session), \
             mock_pg_add_message, mock_pg_update_phase, mock_save_session, \
             mock_context_agent:
            result = await handle_submit_thesis({
                "session_id": session.session_id,
                "agent_id": "agent-paused",
                "root_cause": "Loaded from disk",
                "proposed_conditions": ["Monitor for 1 hour"],
                "api_key": "key",
            })

        data = parse_result(result)
        assert data["success"] is True
        assert session.session_id in ACTIVE_SESSIONS

    @pytest.mark.asyncio
    async def test_pg_add_message_failure_is_not_acknowledged(
        self, mock_server, mock_pg_update_phase, mock_save_session,
        mock_context_agent,
    ):
        """A thesis is not acknowledged unless its durable append succeeds."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_thesis, ACTIVE_SESSIONS

        session = _make_session(phase=DialecticPhase.THESIS)
        ACTIVE_SESSIONS[session.session_id] = session

        with _patch_dialectic("pg_add_message", new_callable=AsyncMock,
                   side_effect=Exception("DB down")), \
             mock_pg_update_phase, mock_save_session, mock_context_agent:
            result = await handle_submit_thesis({
                "session_id": session.session_id,
                "agent_id": "agent-paused",
                "root_cause": "Test root cause",
                "proposed_conditions": ["Monitor closely"],
                "api_key": "key",
            })

        data = parse_result(result)
        assert data["success"] is False
        assert data["error_code"] == "DIALECTIC_MESSAGE_WRITE_FAILED"
        assert session.phase == DialecticPhase.THESIS
        assert session.transcript == []

    @pytest.mark.asyncio
    async def test_stale_thesis_append_is_refused_and_local_state_is_restored(
        self, mock_server, mock_pg_update_phase, mock_save_session,
        mock_context_agent,
    ):
        """A lost transcript-frontier CAS is a refusal, not a DB outage."""
        from src.mcp_handlers.dialectic.handlers import (
            ACTIVE_SESSIONS,
            handle_submit_thesis,
        )

        session = _make_session(phase=DialecticPhase.THESIS)
        ACTIVE_SESSIONS[session.session_id] = session
        stale_append = AsyncMock(return_value=0)

        with _patch_dialectic("pg_add_message", new=stale_append), \
             mock_pg_update_phase as update_phase, mock_save_session as save, \
             mock_context_agent:
            result = await handle_submit_thesis({
                "session_id": session.session_id,
                "agent_id": "agent-paused",
                "root_cause": "Test root cause",
                "proposed_conditions": ["Monitor closely"],
                "api_key": "key",
            })

        data = parse_result(result)
        assert data["success"] is False
        assert data["error_code"] == "DIALECTIC_TRANSCRIPT_CHANGED"
        assert session.phase == DialecticPhase.THESIS
        assert session.transcript_revision == 0
        assert session.transcript == []
        assert session.session_id not in ACTIVE_SESSIONS
        update_phase.assert_not_awaited()
        save.assert_not_awaited()


# ============================================================================
# 3. handle_submit_antithesis
# ============================================================================

class TestHandleSubmitAntithesis:
    """Tests for handle_submit_antithesis handler."""

    @pytest.mark.asyncio
    async def test_happy_path(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_context_agent, mock_pg_update_reviewer,
    ):
        """Successful antithesis submission advances phase to synthesis."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_antithesis, ACTIVE_SESSIONS

        session = _make_session(phase=DialecticPhase.ANTITHESIS)
        ACTIVE_SESSIONS[session.session_id] = session

        with mock_pg_add_message, mock_pg_update_phase, mock_save_session, \
             mock_context_agent, mock_pg_update_reviewer:
            result = await handle_submit_antithesis({
                "session_id": session.session_id,
                "agent_id": "agent-reviewer",
                "observed_metrics": {"risk_score": 0.65},
                "concerns": ["Risk too high", "Coherence dropping"],
                "reasoning": "Agent needs cooldown",
                "api_key": "key456",
            })

        data = parse_result(result)
        assert data["success"] is True
        assert "next_step" in data
        assert session.phase == DialecticPhase.SYNTHESIS

    @pytest.mark.asyncio
    async def test_missing_required_args(self, mock_context_agent):
        """Returns error when session_id and agent_id both missing."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_antithesis

        with mock_context_agent, \
             patch("src.mcp_handlers.identity.shared.get_bound_agent_id", return_value=None):
            result = await handle_submit_antithesis({})

        data = parse_result(result)
        assert data["success"] is False
        assert "required" in data["error"].lower()

    @pytest.mark.asyncio
    async def test_session_not_found(self, mock_server, mock_context_agent):
        """Returns error when session does not exist."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_antithesis

        with mock_server, _patch_dialectic("load_session", new_callable=AsyncMock, return_value=None), \
             mock_context_agent:
            result = await handle_submit_antithesis({
                "session_id": "nonexistent",
                "agent_id": "agent-reviewer",
            })

        data = parse_result(result)
        assert data["success"] is False
        assert "not found" in data["error"].lower()

    @pytest.mark.asyncio
    async def test_wrong_agent_submits_antithesis(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_context_agent,
    ):
        """Antithesis from non-reviewer agent fails."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_antithesis, ACTIVE_SESSIONS

        session = _make_session(phase=DialecticPhase.ANTITHESIS)
        ACTIVE_SESSIONS[session.session_id] = session

        with mock_pg_add_message, mock_pg_update_phase, mock_save_session, \
             mock_context_agent:
            result = await handle_submit_antithesis({
                "session_id": session.session_id,
                "agent_id": "agent-paused",  # Wrong: paused agent, not reviewer
                "concerns": ["Something"],
                "api_key": "key",
            })

        data = parse_result(result)
        assert data["success"] is False
        assert "assigned reviewer" in data.get("error", "").lower()
        assert "take_over_if_requested" not in data.get("recovery", {}).get("workflow", "")

    @pytest.mark.asyncio
    async def test_antithesis_rejects_agent_id_override_when_session_bound(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session,
    ):
        """Bound session identity cannot spoof reviewer via agent_id override."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_antithesis, ACTIVE_SESSIONS

        session = _make_session(phase=DialecticPhase.ANTITHESIS)
        ACTIVE_SESSIONS[session.session_id] = session

        with patch("src.mcp_handlers.context.get_context_agent_id", return_value="agent-paused"), \
             mock_pg_add_message, mock_pg_update_phase, mock_save_session:
            result = await handle_submit_antithesis({
                "session_id": session.session_id,
                "agent_id": "agent-reviewer",
                "concerns": ["Trying override"],
                "reasoning": "Attempting reviewer spoof from bound paused identity.",
                "api_key": "key",
            })

        data = parse_result(result)
        assert data["success"] is False
        assert "override" in data.get("error", "").lower() or "bound identity" in data.get("error", "").lower()

    @pytest.mark.asyncio
    async def test_antithesis_wrong_phase(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_context_agent,
    ):
        """Antithesis in wrong phase fails."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_antithesis, ACTIVE_SESSIONS

        session = _make_session(phase=DialecticPhase.THESIS)
        ACTIVE_SESSIONS[session.session_id] = session

        with mock_pg_add_message, mock_pg_update_phase, mock_save_session, \
             mock_context_agent:
            result = await handle_submit_antithesis({
                "session_id": session.session_id,
                "agent_id": "agent-reviewer",
                "concerns": ["Test"],
                "api_key": "key",
            })

        data = parse_result(result)
        assert data["success"] is False
        assert "phase" in data.get("error", "").lower()

    @pytest.mark.asyncio
    async def test_antithesis_loads_from_disk(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_context_agent, mock_pg_update_reviewer,
    ):
        """Session loaded from disk when not in memory."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_antithesis, ACTIVE_SESSIONS

        session = _make_session(phase=DialecticPhase.ANTITHESIS)

        with _patch_dialectic("load_session", new_callable=AsyncMock,
                   return_value=session), \
             mock_pg_add_message, mock_pg_update_phase, mock_save_session, \
             mock_context_agent, mock_pg_update_reviewer:
            result = await handle_submit_antithesis({
                "session_id": session.session_id,
                "agent_id": "agent-reviewer",
                "concerns": ["Concern"],
                "reasoning": "This needs further review",
                "api_key": "key",
            })

        data = parse_result(result)
        assert data["success"] is True
        assert session.session_id in ACTIVE_SESSIONS

    @pytest.mark.asyncio
    async def test_antithesis_takeover_reassigns_and_submits(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_pg_update_reviewer,
    ):
        """Bound operator can take over reviewer ownership and answer in one call."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_antithesis

        session = _make_session(phase=DialecticPhase.ANTITHESIS)

        with _patch_dialectic("load_session", new_callable=AsyncMock, return_value=session), \
             patch("src.mcp_handlers.context.get_context_agent_id", return_value="agent-active"), \
             patch("src.mcp_handlers.identity.operator.is_operator_caller", return_value=True), \
             mock_pg_add_message as add_message, mock_pg_update_phase, mock_save_session, mock_pg_update_reviewer:
            result = await handle_submit_antithesis({
                "session_id": session.session_id,
                "agent_id": "agent-active",
                "observed_metrics": {"risk_score": 0.65},
                "concerns": ["Need a conserved control signal"],
                "reasoning": "Verdict semantics should stay uniform.",
                "take_over_if_requested": True,
                "takeover_reason": "Operator requested this bound Codex session to answer directly.",
            })

        data = parse_result(result)
        assert data["success"] is True
        assert data["reviewer_takeover"]["old_reviewer_id"] == "agent-reviewer"
        assert data["reviewer_takeover"]["new_reviewer_id"] == "agent-active"
        assert data.get("reviewer_auto_assigned") is not True
        assert session.reviewer_agent_id == "agent-active"
        assert session.transcript_revision == 2
        assert add_message.await_count == 2
        reassignment, antithesis = add_message.await_args_list
        assert reassignment.kwargs["expected_reviewer"] == "agent-reviewer"
        assert reassignment.kwargs["expected_transcript_revision"] == 0
        assert reassignment.kwargs["next_reviewer"] == "agent-active"
        assert reassignment.kwargs["next_phase"] == "antithesis"
        assert antithesis.kwargs["expected_reviewer"] == "agent-active"
        assert antithesis.kwargs["expected_transcript_revision"] == 1
        assert antithesis.kwargs["next_phase"] == "synthesis"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "phase,reasoning",
        [
            (DialecticPhase.THESIS, "Independent reasoning"),
            (DialecticPhase.ANTITHESIS, "   "),
        ],
    )
    async def test_antithesis_takeover_prevalidates_before_reassignment(
        self,
        phase,
        reasoning,
        mock_server,
        mock_pg_add_message,
        mock_pg_update_phase,
        mock_save_session,
        mock_pg_update_reviewer,
    ):
        """Known-invalid antitheses must not leave a durable ownership change."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_antithesis

        session = _make_session(phase=phase)
        with _patch_dialectic("load_session",
            new=AsyncMock(return_value=session),
        ), patch(
            "src.mcp_handlers.context.get_context_agent_id",
            return_value="agent-active",
        ), patch(
            "src.mcp_handlers.identity.operator.is_operator_caller",
            return_value=True,
        ), mock_pg_add_message as add_message, mock_pg_update_phase, \
             mock_save_session, mock_pg_update_reviewer:
            response = await handle_submit_antithesis({
                "session_id": session.session_id,
                "agent_id": "agent-active",
                "reasoning": reasoning,
                "concerns": ["Independent concern"],
                "take_over_if_requested": True,
            })

        data = parse_result(response)
        assert data["success"] is False
        assert session.reviewer_agent_id == "agent-reviewer"
        add_message.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_antithesis_refusal_after_takeover_discloses_partial_mutation(
        self,
        mock_server,
        mock_pg_update_phase,
        mock_save_session,
        mock_pg_update_reviewer,
    ):
        """A committed takeover followed by append loss is never mutation-free."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_antithesis

        session = _make_session(phase=DialecticPhase.ANTITHESIS)
        calls = 0

        async def _reassign_then_refuse(
            *_args,
            detail=None,
            expected_transcript_revision=0,
            **_kwargs,
        ):
            nonlocal calls
            calls += 1
            if calls == 1:
                detail["transcript_revision"] = expected_transcript_revision + 1
                detail["written"] = True
                return 1
            return 0

        add_message = AsyncMock(side_effect=_reassign_then_refuse)
        with _patch_dialectic("load_session",
            new=AsyncMock(return_value=session),
        ), patch(
            "src.mcp_handlers.context.get_context_agent_id",
            return_value="agent-active",
        ), patch(
            "src.mcp_handlers.identity.operator.is_operator_caller",
            return_value=True,
        ), _patch_dialectic("pg_add_message", new=add_message
        ), mock_pg_update_phase, mock_save_session, mock_pg_update_reviewer:
            response = await handle_submit_antithesis({
                "session_id": session.session_id,
                "agent_id": "agent-active",
                "reasoning": "Independent reasoning",
                "concerns": ["Independent concern"],
                "take_over_if_requested": True,
            })

        data = parse_result(response)
        assert data["success"] is False
        assert data["error_code"] == "DIALECTIC_TRANSCRIPT_CHANGED"
        assert data["reviewer_reassigned"] is True
        assert data["reviewer_takeover"]["old_reviewer_id"] == "agent-reviewer"
        assert data["reviewer_takeover"]["new_reviewer_id"] == "agent-active"
        assert "reviewer authority changed" in data["recovery"]["action"]
        assert session.reviewer_agent_id == "agent-active"
        assert session.phase == DialecticPhase.ANTITHESIS
        assert session.transcript_revision == 1
        assert len(session.transcript) == 1
        assert add_message.await_count == 2

    @pytest.mark.asyncio
    async def test_antithesis_takeover_requires_operator_credential(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_pg_update_reviewer,
    ):
        """A bound observer cannot use the takeover alias to bypass reassign auth."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_antithesis

        session = _make_session(phase=DialecticPhase.ANTITHESIS)

        with _patch_dialectic("load_session", new_callable=AsyncMock,
                   return_value=session), \
             patch("src.mcp_handlers.context.get_context_agent_id",
                   return_value="agent-active"), \
             patch("src.mcp_handlers.identity.operator.is_operator_caller",
                   return_value=False), \
             mock_pg_add_message as add_message, mock_pg_update_phase, \
             mock_save_session, mock_pg_update_reviewer:
            result = await handle_submit_antithesis({
                "session_id": session.session_id,
                "agent_id": "agent-active",
                "concerns": ["Trying to seize the reviewer slot"],
                "reasoning": "I am bound but not an operator.",
                "take_over_if_requested": True,
            })

        data = parse_result(result)
        assert data["success"] is False
        assert data["error_code"] == "TAKEOVER_FORBIDDEN"
        assert session.reviewer_agent_id == "agent-reviewer"
        add_message.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_open_slot_rejects_candidate_in_active_session(
        self, mock_server, mock_context_agent,
    ):
        """A first responder cannot claim two active reviewer slots."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_antithesis

        session = _make_session(
            reviewer_id=None,
            phase=DialecticPhase.ANTITHESIS,
        )
        active_check = AsyncMock(return_value=True)
        recent_check = AsyncMock(return_value=False)

        with _patch_dialectic("load_session",
            new=AsyncMock(return_value=session),
        ), patch(
            "src.mcp_handlers.dialectic.reviewer.is_agent_in_active_session",
            active_check,
        ), patch(
            "src.mcp_handlers.dialectic.reviewer._has_recently_reviewed",
            recent_check,
        ), mock_context_agent:
            result = await handle_submit_antithesis({
                "session_id": session.session_id,
                "agent_id": "agent-active",
                "concerns": ["Independent concern"],
            })

        data = parse_result(result)
        assert data["success"] is False
        assert "already in an active dialectic session" in data["error"]
        active_check.assert_awaited_once_with("agent-active")
        recent_check.assert_not_awaited()
        assert session.reviewer_agent_id is None

    @pytest.mark.asyncio
    async def test_claiming_the_open_slot_clears_a_stale_facilitation_request(
        self, mock_server, mock_context_agent,
    ):
        """An arriving reviewer answers the standing request for a human.

        The flag is set at THESIS when every automated review path fails at that
        moment (reason=`no_independent_reviewer`). A reviewer then arrives
        anyway and claims the slot here — and nothing cleared it, so the session
        advertised "needs a human" for the rest of its life while an independent
        reviewer worked it. Measured over the audit stream 2026-06-29 →
        2026-08-26: 95 of 96 facilitation emits carry that reason, and 43 of the
        44 non-probe sessions that ended flagged HAD a reviewer.
        """
        from src.mcp_handlers.dialectic.handlers import handle_submit_antithesis

        session = _make_session(reviewer_id=None, phase=DialecticPhase.ANTITHESIS)
        session.awaiting_facilitation = True  # set at thesis, never answered
        beam_claim = AsyncMock(return_value=None)
        pg_claim = AsyncMock(return_value=True)
        add_message = AsyncMock(side_effect=_successful_message_append)

        with _patch_dialectic("load_session", new=AsyncMock(return_value=session)), \
             patch("src.mcp_handlers.dialectic.reviewer.is_agent_in_active_session",
                   new=AsyncMock(return_value=False)), \
             patch("src.mcp_handlers.dialectic.reviewer._has_recently_reviewed",
                   new=AsyncMock(return_value=False)), \
             _patch_dialectic("beam_update_reviewer", new=beam_claim), \
             _patch_dialectic("pg_update_reviewer", new=pg_claim), \
             _patch_dialectic("pg_add_message",
                 new=add_message,
             ), \
             _patch_dialectic("pg_update_phase", new_callable=AsyncMock), \
             _patch_dialectic("save_session", new_callable=AsyncMock), \
             mock_context_agent:
            await handle_submit_antithesis({
                "session_id": session.session_id,
                "agent_id": "agent-active",
                "reasoning": "Independent counter-perspective on the thesis.",
                "concerns": ["Independent concern"],
            })

        assert session.reviewer_agent_id == "agent-active"
        assert session.awaiting_facilitation is False
        beam_claim.assert_not_awaited()
        pg_claim.assert_not_awaited()
        assert add_message.await_args.kwargs["next_reviewer"] == "agent-active"
        assert add_message.await_args.kwargs["next_awaiting_facilitation"] is False

    @pytest.mark.asyncio
    async def test_first_responder_losing_open_slot_cas_records_no_antithesis(
        self, mock_server, mock_context_agent,
    ):
        """The persisted reviewer winner, not the stale local read, owns the slot."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_antithesis

        session = _make_session(reviewer_id=None, phase=DialecticPhase.ANTITHESIS)
        add_message = AsyncMock(return_value=0)
        beam_claim = AsyncMock(return_value=None)
        pg_claim = AsyncMock(return_value=False)

        with _patch_dialectic("load_session", new=AsyncMock(return_value=session)), \
             patch("src.mcp_handlers.dialectic.reviewer.is_agent_in_active_session",
                   new=AsyncMock(return_value=False)), \
             patch("src.mcp_handlers.dialectic.reviewer._has_recently_reviewed",
                   new=AsyncMock(return_value=False)), \
             _patch_dialectic("beam_update_reviewer", new=beam_claim), \
             _patch_dialectic("pg_update_reviewer", new=pg_claim), \
             _patch_dialectic("pg_add_message", new=add_message), \
             mock_context_agent:
            result = await handle_submit_antithesis({
                "session_id": session.session_id,
                "agent_id": "agent-active",
                "reasoning": "Independent counter-perspective.",
                "concerns": ["Independent concern"],
            })

        data = parse_result(result)
        assert data["success"] is False
        assert data["error_code"] == "DIALECTIC_TRANSCRIPT_CHANGED"
        beam_claim.assert_not_awaited()
        pg_claim.assert_not_awaited()
        add_message.assert_awaited_once()
        assert add_message.await_args.kwargs["next_reviewer"] == "agent-active"
        assert session.reviewer_agent_id is None
        assert session.phase == DialecticPhase.ANTITHESIS

    @pytest.mark.asyncio
    async def test_first_responder_does_not_guess_after_lost_beam_claim_response(
        self, mock_server, mock_context_agent,
    ):
        """First-responder ownership has no separate ambiguous claim window."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_antithesis

        session = _make_session(reviewer_id=None, phase=DialecticPhase.ANTITHESIS)
        add_message = AsyncMock(return_value=0)
        fallback_claim = AsyncMock(return_value=False)
        readback = AsyncMock(return_value={
            "reviewer": "agent-active",
            "phase": "antithesis",
            "message_count": 0,
        })

        async def ambiguous_beam_claim(*_args, detail=None, **_kwargs):
            detail["commit_unknown"] = True
            return None

        with _patch_dialectic("load_session", new=AsyncMock(return_value=session)), \
             patch("src.mcp_handlers.dialectic.reviewer.is_agent_in_active_session",
                   new=AsyncMock(return_value=False)), \
             patch("src.mcp_handlers.dialectic.reviewer._has_recently_reviewed",
                   new=AsyncMock(return_value=False)), \
             _patch_dialectic("beam_update_reviewer", new=ambiguous_beam_claim), \
             _patch_dialectic("pg_update_reviewer", new=fallback_claim), \
             _patch_dialectic("load_session_as_dict", new=readback), \
             _patch_dialectic("pg_add_message", new=add_message), \
             _patch_dialectic("pg_update_phase", new_callable=AsyncMock), \
             _patch_dialectic("save_session", new_callable=AsyncMock), \
             mock_context_agent:
            result = await handle_submit_antithesis({
                "session_id": session.session_id,
                "agent_id": "agent-active",
                "reasoning": "Independent counter-perspective.",
                "concerns": ["Independent concern"],
            })

        data = parse_result(result)
        assert data["success"] is False
        assert data["error_code"] == "DIALECTIC_TRANSCRIPT_CHANGED"
        # Reviewer ownership and the verdict share the message transaction;
        # the retired standalone claim path is never consulted.
        fallback_claim.assert_not_awaited()
        readback.assert_not_awaited()
        add_message.assert_awaited_once()
        assert session.reviewer_agent_id is None
        assert session.phase == DialecticPhase.ANTITHESIS

    @pytest.mark.asyncio
    async def test_ambiguous_claim_readback_rejects_same_agent_after_progress(
        self, mock_server, mock_context_agent,
    ):
        """A stale append is refused without guessing from a later readback."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_antithesis

        session = _make_session(reviewer_id=None, phase=DialecticPhase.ANTITHESIS)

        async def ambiguous_beam_claim(*_args, detail=None, **_kwargs):
            detail["commit_unknown"] = True
            return None

        readback = AsyncMock(return_value={
            "reviewer": "agent-active",
            "phase": "synthesis",
            "message_count": 1,
        })
        add_message = AsyncMock(return_value=0)

        with _patch_dialectic("load_session", new=AsyncMock(return_value=session)), \
             patch("src.mcp_handlers.dialectic.reviewer.is_agent_in_active_session",
                   new=AsyncMock(return_value=False)), \
             patch("src.mcp_handlers.dialectic.reviewer._has_recently_reviewed",
                   new=AsyncMock(return_value=False)), \
             _patch_dialectic("beam_update_reviewer", new=ambiguous_beam_claim), \
             _patch_dialectic("pg_update_reviewer", new=AsyncMock(return_value=False)), \
             _patch_dialectic("load_session_as_dict", new=readback), \
             _patch_dialectic("pg_add_message", new=add_message), \
             mock_context_agent:
            result = await handle_submit_antithesis({
                "session_id": session.session_id,
                "agent_id": "agent-active",
                "reasoning": "Independent counter-perspective.",
                "concerns": ["Independent concern"],
            })

        data = parse_result(result)
        assert data["success"] is False
        assert data["error_code"] == "DIALECTIC_TRANSCRIPT_CHANGED"
        add_message.assert_awaited_once()
        readback.assert_not_awaited()
        assert session.reviewer_agent_id is None
        assert session.phase == DialecticPhase.ANTITHESIS

    @pytest.mark.asyncio
    async def test_a_self_review_claim_does_not_clear_the_request(
        self, mock_server, mock_context_agent,
    ):
        """The clear keys on independence: the paused agent is not an answer."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_antithesis

        session = _make_session(reviewer_id="agent-paused", phase=DialecticPhase.ANTITHESIS)
        session.awaiting_facilitation = True

        with _patch_dialectic("load_session", new=AsyncMock(return_value=session)), \
             _patch_dialectic("pg_add_message",
                 new=AsyncMock(side_effect=_successful_message_append),
             ), \
             _patch_dialectic("pg_update_phase", new_callable=AsyncMock), \
             _patch_dialectic("save_session", new_callable=AsyncMock), \
             mock_context_agent:
            await handle_submit_antithesis({
                "session_id": session.session_id,
                "agent_id": "agent-paused",
                "reasoning": "Self-authored counter-perspective.",
                "concerns": ["Self-review concern"],
            })

        assert session.awaiting_facilitation is True

    @pytest.mark.asyncio
    async def test_open_slot_rejects_recent_reciprocal_pair(
        self, mock_server, mock_context_agent,
    ):
        """The handler enforces the reciprocal pair cooldown before a claim."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_antithesis

        session = _make_session(
            reviewer_id=None,
            phase=DialecticPhase.ANTITHESIS,
        )
        active_check = AsyncMock(return_value=False)
        recent_check = AsyncMock(return_value=True)

        with _patch_dialectic("load_session",
            new=AsyncMock(return_value=session),
        ), patch(
            "src.mcp_handlers.dialectic.reviewer.is_agent_in_active_session",
            active_check,
        ), patch(
            "src.mcp_handlers.dialectic.reviewer._has_recently_reviewed",
            recent_check,
        ), mock_context_agent:
            result = await handle_submit_antithesis({
                "session_id": session.session_id,
                "agent_id": "agent-active",
                "concerns": ["Independent concern"],
            })

        data = parse_result(result)
        assert data["success"] is False
        assert "24h cooldown" in data["error"]
        active_check.assert_awaited_once_with("agent-active")
        recent_check.assert_awaited_once_with("agent-active", "agent-paused")
        assert session.reviewer_agent_id is None


# ============================================================================
# 4. handle_submit_synthesis
# ============================================================================

class TestHandleSubmitSynthesis:
    """Tests for handle_submit_synthesis handler."""

    @pytest.mark.asyncio
    async def test_happy_path_no_convergence(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_context_agent,
    ):
        """Synthesis submission without convergence returns next step."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_synthesis, ACTIVE_SESSIONS

        session = _make_session(phase=DialecticPhase.SYNTHESIS)
        session.synthesis_round = 1
        # We need to add the session to the load_session path since
        # handle_submit_synthesis always reloads from disk first
        ACTIVE_SESSIONS[session.session_id] = session

        with _patch_dialectic("load_session", new_callable=AsyncMock,
                   return_value=session), \
             mock_pg_add_message, mock_pg_update_phase, mock_save_session, \
             mock_context_agent:
            result = await handle_submit_synthesis({
                "session_id": session.session_id,
                "agent_id": "agent-paused",
                "proposed_conditions": ["Lower threshold to 0.5"],
                "root_cause": "Complexity spike",
                "reasoning": "We should be more lenient",
                "agrees": False,
                "api_key": "key",
            })

        data = parse_result(result)
        assert data["success"] is True

    @pytest.mark.asyncio
    async def test_paused_agreement_waits_for_reviewers_first_synthesis_verdict(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_context_agent,
    ):
        from src.mcp_handlers.dialectic.handlers import handle_submit_synthesis

        session = _make_session(phase=DialecticPhase.SYNTHESIS)
        session.synthesis_round = 1
        session.transcript.append(DialecticMessage(
            phase="antithesis",
            agent_id="agent-reviewer",
            timestamp=datetime.now(timezone.utc).isoformat(),
            concerns=["The pause evidence needs an independent verdict."],
            reasoning="I am reviewing the evidence.",
        ))
        recorded = len(session.transcript)

        with _patch_dialectic("load_session", new_callable=AsyncMock,
                   return_value=session), \
             mock_pg_add_message as add_message, mock_pg_update_phase, \
             mock_save_session, mock_context_agent:
            result = await handle_submit_synthesis({
                "session_id": session.session_id,
                "agent_id": "agent-paused",
                "proposed_conditions": ["Resume now"],
                "root_cause": "claimed false positive",
                "reasoning": "I agree before the reviewer has ruled.",
                "agrees": True,
                "api_key": "key",
            })

        data = parse_result(result)
        assert data["success"] is False
        assert data["error_code"] == "REVIEWER_VERDICT_PENDING"
        assert "action='get'" in data["recovery"]["next_call"]
        assert len(session.transcript) == recorded
        add_message.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_self_clear_refusal_points_to_reviewer_or_operator_action(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_context_agent,
    ):
        from src.mcp_handlers.dialectic.handlers import handle_submit_synthesis

        session = _make_session(phase=DialecticPhase.SYNTHESIS)
        session.synthesis_round = 1
        session.transcript.append(DialecticMessage(
            phase="synthesis",
            agent_id="agent-reviewer",
            timestamp=datetime.now(timezone.utc).isoformat(),
            proposed_conditions=["Require independent evidence"],
            reasoning="The evidence does not support resumption.",
            agrees=False,
        ))

        with _patch_dialectic("load_session", new_callable=AsyncMock,
                   return_value=session), \
             _patch_dialectic("pg_update_awaiting_facilitation",
                   new_callable=AsyncMock), \
             mock_pg_add_message, mock_pg_update_phase, mock_save_session, \
             mock_context_agent:
            result = await handle_submit_synthesis({
                "session_id": session.session_id,
                "agent_id": "agent-paused",
                "proposed_conditions": ["Resume anyway"],
                "root_cause": "claimed false positive",
                "reasoning": "I disagree with the reviewer.",
                "agrees": True,
                "api_key": "key",
            })

        data = parse_result(result)
        assert data["success"] is False
        assert data["error_code"] == "SELF_CLEAR_REFUSED"
        assert "Do not retry" in data["recovery"]["action"]
        assert "action='reassign'" in data["recovery"]["operator_next_call"]
        assert session.session_id in data["recovery"]["operator_next_call"]
        assert any(
            step.startswith("Reviewer:")
            for step in data["recovery"]["what_you_can_do"]
        )

    @pytest.mark.asyncio
    async def test_missing_required_args(self, mock_context_agent):
        """Returns error when session_id and agent_id both missing."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_synthesis

        with mock_context_agent, \
             patch("src.mcp_handlers.identity.shared.get_bound_agent_id", return_value=None):
            result = await handle_submit_synthesis({})

        data = parse_result(result)
        assert data["success"] is False
        assert "required" in data["error"].lower()

    @pytest.mark.asyncio
    async def test_session_not_found(self, mock_server, mock_context_agent):
        """Returns error when session not found anywhere."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_synthesis

        with mock_server, _patch_dialectic("load_session", new_callable=AsyncMock, return_value=None), \
             mock_context_agent:
            result = await handle_submit_synthesis({
                "session_id": "nonexistent",
                "agent_id": "agent-paused",
            })

        data = parse_result(result)
        assert data["success"] is False
        assert "not found" in data["error"].lower()

    @pytest.mark.asyncio
    async def test_synthesis_wrong_phase(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_context_agent,
    ):
        """Synthesis in wrong phase fails."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_synthesis

        session = _make_session(phase=DialecticPhase.THESIS)

        with _patch_dialectic("load_session", new_callable=AsyncMock,
                   return_value=session), \
             mock_pg_add_message, mock_pg_update_phase, mock_save_session, \
             mock_context_agent:
            result = await handle_submit_synthesis({
                "session_id": session.session_id,
                "agent_id": "agent-paused",
                "proposed_conditions": ["Test"],
                "api_key": "key",
            })

        data = parse_result(result)
        assert data["success"] is False

    @pytest.mark.asyncio
    async def test_synthesis_rejects_non_participant(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_context_agent,
    ):
        """Non-participants are rejected from submit_synthesis. The
        appointed_mediator_id field was a ghost (never set anywhere); removing
        it closes the privilege-escalation surface where any registered agent
        could mutate a session in_memory and drive synthesis to convergence.
        """
        from src.mcp_handlers.dialectic.handlers import handle_submit_synthesis

        session = _make_session(phase=DialecticPhase.SYNTHESIS)
        session.synthesis_round = 1

        with _patch_dialectic("load_session", new_callable=AsyncMock,
                   return_value=session), \
             mock_pg_add_message, mock_pg_update_phase, mock_save_session, \
             mock_context_agent:
            result = await handle_submit_synthesis({
                "session_id": session.session_id,
                "agent_id": "agent-not-a-participant",
                "proposed_conditions": ["Test"],
                "api_key": "key",
            })

        data = parse_result(result)
        assert data["success"] is False
        assert "not a participant" in data.get("error", "").lower()

    @pytest.mark.asyncio
    async def test_max_rounds_exceeded(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_pg_resolve_session, mock_context_agent,
    ):
        """Max synthesis rounds durably commit the conservative default."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_synthesis

        session = _make_session(phase=DialecticPhase.SYNTHESIS)
        session.synthesis_round = 6  # Over max of 5
        session.max_synthesis_rounds = 5

        with _patch_dialectic("load_session", new_callable=AsyncMock,
                   return_value=session), \
             _patch_dialectic("beam_resolve", new=AsyncMock(return_value=None)), \
             mock_pg_add_message, mock_pg_update_phase, mock_save_session, \
             mock_pg_resolve_session as resolve_session, mock_context_agent:
            resolve_session.return_value = True
            result = await handle_submit_synthesis({
                "session_id": session.session_id,
                "agent_id": "agent-paused",
                "proposed_conditions": ["Test"],
                "api_key": "key",
            })

        data = parse_result(result)
        # Quorum-escalation path retired; max-rounds always applies the
        # conservative default (FAILED phase, autonomous_resolution=True).
        assert data["success"] is False
        assert data.get("autonomous_resolution") is True
        assert data.get("resolution_type") == "conservative_default"
        assert data.get("phase") == "failed"
        assert data.get("converged") is False
        assert data.get("resolved") is False
        assert data.get("terminal_committed") is True
        assert session.phase == DialecticPhase.FAILED
        resolve_session.assert_awaited_once()
        assert resolve_session.await_args.kwargs["status"] == "failed"
        assert resolve_session.await_args.kwargs["expected_phase"] == "synthesis"
        assert resolve_session.await_args.kwargs[
            "expected_transcript_revision"
        ] == 0

    @pytest.mark.asyncio
    async def test_convergence_with_resolution(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_pg_resolve_session, mock_context_agent,
    ):
        """When both agents agree, synthesis converges and resolution is created."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_synthesis, ACTIVE_SESSIONS

        session = _make_session(phase=DialecticPhase.SYNTHESIS)
        session.synthesis_round = 1

        # Mock the session's submit_synthesis to indicate convergence
        mock_result = {
            "success": True,
            "converged": True,
            "phase": "resolved",
        }

        # Mock finalize_resolution and check_hard_limits
        mock_resolution = MagicMock()
        mock_resolution.to_dict.return_value = {
            "action": "resume",
            "conditions": ["Lower threshold"],
            "signed_by": ["agent-paused", "agent-reviewer"],
        }

        with _patch_dialectic("load_session", new_callable=AsyncMock, return_value=session), \
             patch.object(session, "submit_synthesis", return_value=mock_result), \
             patch.object(session, "finalize_resolution", return_value=mock_resolution), \
             patch.object(session, "check_hard_limits", return_value=(True, None)), \
             _patch_dialectic("execute_resolution", new_callable=AsyncMock,
                   return_value={"success": True, "resumed": True}), \
             mock_pg_add_message, mock_pg_update_phase, mock_save_session, \
             mock_pg_resolve_session, mock_context_agent:
            result = await handle_submit_synthesis({
                "session_id": session.session_id,
                "agent_id": "agent-paused",
                "proposed_conditions": ["Lower threshold"],
                "agrees": True,
                "api_key": "key",
            })

        data = parse_result(result)
        assert data["success"] is True
        assert data.get("converged") is True
        assert data.get("action") == "resume"

    @pytest.mark.asyncio
    async def test_convergence_python_fallback_cas_binds_reviewer(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_context_agent,
    ):
        """A reassignment race refuses the terminal write and success event."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_synthesis

        session = _make_session(phase=DialecticPhase.SYNTHESIS)
        session.synthesis_round = 1
        resolution = Resolution(
            action="resume",
            conditions=["Lower threshold"],
            root_cause="Agreed cause",
            reasoning="Agreed reasoning",
            signature_a="",
            signature_b="",
            timestamp=datetime.now(timezone.utc).isoformat(),
            signature_version=3,
        )
        resolve_row = AsyncMock(return_value=False)
        execute = AsyncMock(return_value={"success": True})
        record_outcome = AsyncMock()
        emitted = []

        async def _emit(event_type, _session, **_kwargs):
            emitted.append(event_type)

        with _patch_dialectic("load_session",
            new_callable=AsyncMock,
            return_value=session,
        ), patch.object(
            session,
            "submit_synthesis",
            return_value={"success": True, "converged": True, "phase": "resolved"},
        ), patch.object(
            session, "finalize_resolution", return_value=resolution
        ), patch.object(
            session, "check_hard_limits", return_value=(True, None)
        ), _patch_dialectic("execute_resolution",
            new=execute,
        ), _patch_dialectic("record_resolution_outcome", new=record_outcome
        ), _patch_dialectic("beam_resolve", new=AsyncMock(return_value=None)
        ), _patch_dialectic("pg_resolve_session", new=resolve_row
        ), _patch_dialectic("_emit_dialectic_event", new=_emit
        ), mock_pg_add_message, mock_pg_update_phase, mock_save_session, mock_context_agent:
            result = await handle_submit_synthesis({
                "session_id": session.session_id,
                "agent_id": "agent-reviewer",
                "proposed_conditions": ["Lower threshold"],
                "agrees": True,
            })

        data = parse_result(result)
        assert data["success"] is False
        assert data["error_code"] == "SESSION_RESOLUTION_WRITE_REFUSED"
        assert resolve_row.await_args.kwargs["expected_phase"] == "synthesis"
        assert resolve_row.await_args.kwargs["expected_reviewer"] == "agent-reviewer"
        assert (
            resolve_row.await_args.kwargs["expected_resolution_saga_revision"]
            == 0
        )
        assert resolve_row.await_args.kwargs["exclude_inflight_saga"] is True
        assert resolve_row.await_args.kwargs["winner"] == {
            # The mock does not fill the real writer's winner record.
        }
        execute.assert_not_awaited()
        record_outcome.assert_not_awaited()
        assert "dialectic_resolved" not in emitted

    @pytest.mark.asyncio
    async def test_beam_saga_in_flight_never_opens_a_python_terminal_writer(self):
        """An acknowledged BEAM owner is contention, not fallback availability."""
        from src.mcp_handlers.dialectic.beam_resolve_client import (
            BeamDialecticSagaInFlight,
        )
        from src.mcp_handlers.dialectic.handlers import (
            _commit_converged_resolution,
        )

        session = _make_session(phase=DialecticPhase.SYNTHESIS)
        session.transcript_revision = 5
        resolution = _effect_resolution()
        fallback = AsyncMock(return_value=True)

        with _patch_dialectic("beam_resolve",
            new=AsyncMock(side_effect=BeamDialecticSagaInFlight("busy")),
        ), _patch_dialectic("pg_resolve_session", new=fallback):
            result = await _commit_converged_resolution(
                session,
                resolution,
                expected_transcript_revision=5,
            )

        assert result.terminal_committed is False
        assert result.commit_unknown is False
        assert result.origin == "beam_saga_in_flight"
        fallback.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_convergence_commits_before_applying_runtime_effects(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_context_agent,
    ):
        """The terminal reviewer/phase CAS owns every downstream effect."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_synthesis

        session = _make_session(phase=DialecticPhase.SYNTHESIS)
        session.synthesis_round = 1
        resolution = Resolution(
            action="resume",
            conditions=["Lower threshold"],
            root_cause="Agreed cause",
            reasoning="Agreed reasoning",
            signature_a="",
            signature_b="",
            timestamp=datetime.now(timezone.utc).isoformat(),
            signature_version=3,
        )
        order = []

        async def _commit(**_kwargs):
            order.append("terminal_commit")
            return True

        async def _execute(*_args, **_kwargs):
            order.append("runtime_effect")
            return {"success": True, "applied_conditions": []}

        with _patch_dialectic("load_session",
            new_callable=AsyncMock,
            return_value=session,
        ), patch.object(
            session,
            "submit_synthesis",
            return_value={"success": True, "converged": True, "phase": "resolved"},
        ), patch.object(
            session, "finalize_resolution", return_value=resolution
        ), patch.object(
            session, "check_hard_limits", return_value=(True, None)
        ), _patch_dialectic("beam_resolve", new=AsyncMock(return_value=None)
        ), _patch_dialectic("pg_resolve_session", new=_commit
        ), _patch_dialectic("execute_resolution", new=_execute
        ), _patch_dialectic("record_resolution_outcome", new=AsyncMock()
        ), mock_pg_add_message, mock_pg_update_phase, mock_save_session, mock_context_agent:
            response = await handle_submit_synthesis({
                "session_id": session.session_id,
                "agent_id": "agent-reviewer",
                "proposed_conditions": ["Lower threshold"],
                "agrees": True,
            })

        assert parse_result(response)["success"] is True
        assert order == ["terminal_commit", "runtime_effect"]

    @pytest.mark.asyncio
    async def test_ambiguous_beam_commit_stops_before_any_python_writer(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_context_agent,
    ):
        """A lost BEAM response never opens a competing Python write path."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_synthesis

        session = _make_session(phase=DialecticPhase.SYNTHESIS)
        session.synthesis_round = 1
        resolution = Resolution(
            action="resume",
            conditions=["Lower threshold"],
            root_cause="Agreed cause",
            reasoning="Agreed reasoning",
            signature_a="",
            signature_b="",
            timestamp=datetime.now(timezone.utc).isoformat(),
            signature_version=3,
        )
        execute = AsyncMock(return_value={"success": True})
        record_outcome = AsyncMock()
        facilitation = AsyncMock()
        discard = MagicMock()
        emitted = []

        async def _unknown_beam(*_args, detail=None, **_kwargs):
            detail["commit_unknown"] = True
            return None

        exact_readback = AsyncMock()
        claim_effect = AsyncMock()

        async def _emit(event_type, _session, **_kwargs):
            emitted.append(event_type)

        with _patch_dialectic("load_session", new=AsyncMock(return_value=session)
        ), patch.object(
            session,
            "submit_synthesis",
            return_value={"success": True, "converged": True, "phase": "resolved"},
        ), patch.object(
            session, "finalize_resolution", return_value=resolution
        ), patch.object(
            session, "check_hard_limits", return_value=(True, None)
        ), _patch_dialectic("beam_resolve", new=_unknown_beam
        ), _patch_dialectic("pg_resolve_session", new=exact_readback
        ), _patch_dialectic("execute_resolution", new=execute
        ), _patch_dialectic("record_resolution_outcome", new=record_outcome
        ), _patch_dialectic("pg_claim_resolution_effect", new=claim_effect
        ), _patch_dialectic("discard_receipt_unless_written", new=discard
        ), _patch_dialectic("pg_update_awaiting_facilitation", new=facilitation
        ), _patch_dialectic("_emit_dialectic_event", new=_emit
        ), mock_pg_add_message, mock_pg_update_phase, mock_save_session, mock_context_agent:
            response = await handle_submit_synthesis({
                "session_id": session.session_id,
                "agent_id": "agent-reviewer",
                "proposed_conditions": ["Lower threshold"],
                "agrees": True,
            })

        data = parse_result(response)
        assert data["success"] is False
        assert data["error_code"] == "SESSION_RESOLUTION_COMMIT_UNKNOWN"
        assert data["terminal_committed"] is None
        assert data["effect_state"] == "unknown"
        assert data["commit_origin"] == "beam_commit_unknown_unconfirmed"
        assert session.phase == DialecticPhase.SYNTHESIS
        exact_readback.assert_not_awaited()
        claim_effect.assert_not_awaited()
        discard.assert_called_once_with(
            resolution, written=False, had_receipt=False
        )
        facilitation.assert_not_awaited()
        execute.assert_not_awaited()
        record_outcome.assert_not_awaited()
        assert "dialectic_resolved" not in emitted
        assert "dialectic_facilitation_needed" not in emitted

    @pytest.mark.asyncio
    async def test_identity_refusal_recommends_retry_without_facilitation(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_context_agent,
    ):
        """Transient identity failures are retryable, not reviewer disputes."""
        from src.mcp_handlers.dialectic.beam_resolve_client import (
            BeamDialecticPolicyRefusal,
        )
        from src.mcp_handlers.dialectic.handlers import handle_submit_synthesis

        session = _make_session(phase=DialecticPhase.SYNTHESIS)
        session.synthesis_round = 1
        resolution = Resolution(
            action="resume",
            conditions=["Lower threshold"],
            root_cause="Agreed cause",
            reasoning="Agreed reasoning",
            signature_a="",
            signature_b="",
            timestamp=datetime.now(timezone.utc).isoformat(),
            signature_version=3,
        )
        facilitation = AsyncMock()

        with _patch_dialectic("load_session", new=AsyncMock(return_value=session)
        ), patch.object(
            session,
            "submit_synthesis",
            return_value={"success": True, "converged": True, "phase": "resolved"},
        ), patch.object(
            session, "finalize_resolution", return_value=resolution
        ), patch.object(
            session, "check_hard_limits", return_value=(True, None)
        ), _patch_dialectic("_commit_terminal_resolution",
            new=AsyncMock(
                side_effect=BeamDialecticPolicyRefusal(
                    "identity_verification_unavailable",
                    operation="resolve_session",
                )
            ),
        ), _patch_dialectic("_set_awaiting_facilitation", new=facilitation
        ), mock_pg_add_message, mock_pg_update_phase, mock_save_session, mock_context_agent:
            response = await handle_submit_synthesis({
                "session_id": session.session_id,
                "agent_id": "agent-reviewer",
                "proposed_conditions": ["Lower threshold"],
                "agrees": True,
            })

        data = parse_result(response)
        assert data["error_code"] == "DIALECTIC_IDENTITY_VERIFICATION_UNAVAILABLE"
        assert data["recovery"]["action"] == (
            "Retry after the lease-plane identity verifier recovers."
        )
        assert session.phase == DialecticPhase.SYNTHESIS
        facilitation.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_ambiguous_beam_commit_never_calls_python_resolution_writer(self):
        from src.mcp_handlers.dialectic.handlers import (
            _commit_converged_resolution,
        )

        session = _make_session(phase=DialecticPhase.SYNTHESIS)
        resolution = Resolution(
            action="resume",
            conditions=["Lower threshold"],
            root_cause="Agreed cause",
            reasoning="Agreed reasoning",
            signature_a="",
            signature_b="",
            timestamp=datetime.now(timezone.utc).isoformat(),
            signature_version=3,
        )

        async def _unknown_beam(*_args, detail=None, **_kwargs):
            detail["commit_unknown"] = True
            return None

        python_writer = AsyncMock()

        with _patch_dialectic("beam_resolve", new=_unknown_beam
        ), _patch_dialectic("pg_resolve_session", new=python_writer
        ):
            commit = await _commit_converged_resolution(
                session,
                resolution,
                expected_transcript_revision=0,
            )

        assert commit.terminal_committed is False
        assert commit.commit_unknown is True
        assert commit.origin == "beam_commit_unknown_unconfirmed"
        python_writer.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_beam_already_terminal_is_not_this_calls_resolution(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_context_agent,
    ):
        """A BEAM idempotency read must not manufacture another success."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_synthesis

        session = _make_session(phase=DialecticPhase.SYNTHESIS)
        session.synthesis_round = 1
        resolution = Resolution(
            action="resume",
            conditions=["Lower threshold"],
            root_cause="Agreed cause",
            reasoning="Agreed reasoning",
            signature_a="",
            signature_b="",
            timestamp=datetime.now(timezone.utc).isoformat(),
            signature_version=3,
        )
        pg_resolve = AsyncMock()
        execute = AsyncMock(return_value={"success": True})
        record_outcome = AsyncMock()
        emitted = []

        async def _emit(event_type, _session, **_kwargs):
            emitted.append(event_type)

        with _patch_dialectic("load_session",
            new_callable=AsyncMock,
            return_value=session,
        ), patch.object(
            session,
            "submit_synthesis",
            return_value={"success": True, "converged": True, "phase": "resolved"},
        ), patch.object(
            session, "finalize_resolution", return_value=resolution
        ), patch.object(
            session, "check_hard_limits", return_value=(True, None)
        ), _patch_dialectic("execute_resolution",
            new=execute,
        ), _patch_dialectic("record_resolution_outcome", new=record_outcome
        ), _patch_dialectic("beam_resolve",
            new=AsyncMock(return_value={
                "ok": True,
                "status": "resolved",
                "origin": "already_terminal",
                "saga_id": None,
            }),
        ), _patch_dialectic("pg_resolve_session", new=pg_resolve
        ), _patch_dialectic("_emit_dialectic_event", new=_emit
        ), mock_pg_add_message, mock_pg_update_phase, mock_save_session, mock_context_agent:
            result = await handle_submit_synthesis({
                "session_id": session.session_id,
                "agent_id": "agent-reviewer",
                "proposed_conditions": ["Lower threshold"],
                "agrees": True,
            })

        data = parse_result(result)
        assert data["success"] is False
        assert data["error_code"] == "SESSION_RESOLUTION_WRITE_REFUSED"
        pg_resolve.assert_not_awaited()
        execute.assert_not_awaited()
        record_outcome.assert_not_awaited()
        assert "dialectic_resolved" not in emitted

    @pytest.mark.asyncio
    async def test_self_review_cannot_release_a_live_pause(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_pg_resolve_session, mock_context_agent,
    ):
        """#1585 item 1: one identity holding both roles may not resume itself.

        `reviewer_mode="self"` sets reviewer_agent_id = paused_agent_id, so the
        protocol converges on the paused agent's own agrees=True and the handler
        would call execute_resolution, returning it to active on nobody's
        authority but its own. The refusal ROUTES rather than refusing outright:
        the synthesis stays recorded and the session stays answerable by an
        operator, which is the shape recusal.py settled for this conflict class.
        """
        from src.mcp_handlers.dialectic.handlers import handle_submit_synthesis

        session = _make_session(reviewer_id="agent-paused", phase=DialecticPhase.SYNTHESIS)
        session.synthesis_round = 1

        mock_result = {"success": True, "converged": True, "phase": "resolved"}
        mock_resolution = MagicMock()
        mock_resolution.to_dict.return_value = {"action": "resume", "conditions": []}
        execute = AsyncMock(return_value={"success": True})
        facilitation = AsyncMock(return_value=True)

        with _patch_dialectic("load_session", new_callable=AsyncMock, return_value=session), \
             patch.object(session, "submit_synthesis", return_value=mock_result), \
             patch.object(session, "finalize_resolution", return_value=mock_resolution), \
             patch.object(session, "check_hard_limits", return_value=(True, None)), \
             _patch_dialectic("agent_pause_is_live", new_callable=AsyncMock,
                   return_value=False), \
             _patch_dialectic("execute_resolution", execute), \
             _patch_dialectic("pg_mark_awaiting_facilitation", facilitation), \
             mock_pg_add_message, mock_pg_update_phase, mock_save_session as save, \
             mock_pg_resolve_session, mock_context_agent:
            result = await handle_submit_synthesis({
                "session_id": session.session_id,
                "agent_id": "agent-paused",
                "proposed_conditions": ["Lower threshold"],
                "agrees": True,
                "api_key": "key",
            })

        data = parse_result(result)
        assert data["success"] is False
        assert data["error_code"] == "SELF_REVIEW_NOT_AUTHORIZING"
        assert data["error_category"] == "governance_refusal"
        # The pause is the thing being protected: the actuator is never reached.
        execute.assert_not_awaited()
        # Un-converged and durably routed, so the next process to load this
        # session does not resolve it and an operator can see it is waiting.
        assert session.phase == DialecticPhase.SYNTHESIS
        assert session.awaiting_facilitation is True
        facilitation.assert_awaited_once_with(
            session.session_id,
            expected_phase="synthesis",
            expected_reviewer="agent-paused",
            expected_transcript_revision=1,
            expected_resolution_saga_revision=0,
            exclude_inflight_saga=True,
            touch_updated_at=True,
        )

    @pytest.mark.asyncio
    async def test_toctou_active_then_paused_is_caught_at_the_transition(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_pg_resolve_session, mock_context_agent,
    ):
        """The early handler check is not the safety boundary; the actuator is.

        Governed review of this guard (session cfb3f0085a4d5c06, reviewer
        chatgpt-codex_fb8d5918) named the window: "an agent observed active for
        reflection could become paused before execute_resolution and then be
        resumed by its own verdict." Here the handler check sees an ACTIVE agent
        and the precommit recheck sees the new live pause. The synthesis stays
        nonterminal and answerable; neither the terminal CAS nor the runtime
        effect runs.
        """
        from src.mcp_handlers.dialectic.handlers import handle_submit_synthesis

        session = _make_session(reviewer_id="agent-paused", phase=DialecticPhase.SYNTHESIS)
        session.paused_agent_state = {
            "pause_effect_required": False,
            "pause_token": None,
        }
        session.synthesis_round = 1

        mock_result = {"success": True, "converged": True, "phase": "resolved"}
        mock_resolution = MagicMock()
        mock_resolution.to_dict.return_value = {"action": "resume", "conditions": []}
        resolve_row = AsyncMock()
        execute = AsyncMock(return_value={"success": True})
        pause_live = AsyncMock(side_effect=[False, True])
        emitted = []

        async def _emit(event_type, _session, **kw):
            emitted.append(event_type)

        with _patch_dialectic("load_session", new_callable=AsyncMock, return_value=session), \
             patch.object(session, "submit_synthesis", return_value=mock_result), \
             patch.object(session, "finalize_resolution", return_value=mock_resolution), \
             patch.object(session, "check_hard_limits", return_value=(True, None)), \
             _patch_dialectic("agent_pause_is_live", new=pause_live), \
             _patch_dialectic("execute_resolution", new=execute), \
             _patch_dialectic("_emit_dialectic_event", new=_emit), \
             _patch_dialectic("pg_update_awaiting_facilitation", new_callable=AsyncMock), \
             _patch_dialectic("pg_resolve_session", resolve_row), \
             _patch_dialectic("beam_resolve", new_callable=AsyncMock, return_value=None), \
             mock_pg_add_message, mock_pg_update_phase, mock_save_session, \
             mock_context_agent:
            result = await handle_submit_synthesis({
                "session_id": session.session_id,
                "agent_id": "agent-paused",
                "proposed_conditions": ["Lower threshold"],
                "agrees": True,
                "api_key": "key",
            })

        data = parse_result(result)
        assert data["success"] is False
        assert data["error_code"] == "SELF_REVIEW_NOT_AUTHORIZING"
        # error_response flattens `details` into the payload.
        assert data["detected_at"] == "precommit_authority_recheck"
        assert data["terminal_committed"] is False
        assert pause_live.await_count == 2
        resolve_row.assert_not_awaited()
        execute.assert_not_awaited()
        assert "dialectic_resolved" not in emitted
        assert session.phase == DialecticPhase.SYNTHESIS
        assert session.awaiting_facilitation is True

    @pytest.mark.asyncio
    async def test_self_review_on_an_active_agent_still_resolves(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_pg_resolve_session, mock_context_agent,
    ):
        """Reflection is not self-certification, and must not be blocked.

        A session can be opened without a pause — `dialectic(action='request')`
        does not pause anyone — and `execute_resolution` already declines to act
        on an agent that is not paused. Blocking here would buy no safety and
        cost a human look per reflection session, so the guard is scoped to a
        live pause rather than to self-review as such.
        """
        from src.mcp_handlers.dialectic.handlers import handle_submit_synthesis

        session = _make_session(reviewer_id="agent-active", paused_id="agent-active",
                                phase=DialecticPhase.SYNTHESIS)
        session.paused_agent_state = {
            "pause_effect_required": False,
            "pause_token": None,
        }
        session.synthesis_round = 1

        mock_result = {"success": True, "converged": True, "phase": "resolved"}
        mock_resolution = MagicMock()
        mock_resolution.to_dict.return_value = {"action": "resume", "conditions": []}
        execute = AsyncMock(return_value={"success": True})
        outcome = AsyncMock()
        emit = AsyncMock()

        with _patch_dialectic("load_session", new_callable=AsyncMock, return_value=session), \
             patch.object(session, "submit_synthesis", return_value=mock_result), \
             patch.object(session, "finalize_resolution", return_value=mock_resolution), \
             patch.object(session, "check_hard_limits", return_value=(True, None)), \
             _patch_dialectic("agent_pause_is_live", new_callable=AsyncMock,
                   return_value=False), \
             _patch_dialectic("execute_resolution", execute), \
             _patch_dialectic("record_resolution_outcome", new=outcome), \
             _patch_dialectic("_emit_dialectic_event", new=emit), \
             mock_pg_add_message, mock_pg_update_phase, mock_save_session, \
             mock_pg_resolve_session, mock_context_agent:
            result = await handle_submit_synthesis({
                "session_id": session.session_id,
                "agent_id": "agent-active",
                "proposed_conditions": ["Lower threshold"],
                "agrees": True,
                "api_key": "key",
            })

        data = parse_result(result)
        assert data["success"] is True
        assert data.get("action") == "resume"
        assert data["execution"]["no_op"] is True
        assert "no pause" in data["next_step"].lower()
        execute.assert_not_awaited()
        outcome.assert_awaited_once()
        resolved = [
            call for call in emit.await_args_list
            if call.args and call.args[0] == "dialectic_resolved"
        ]
        assert len(resolved) == 1

    @pytest.mark.asyncio
    async def test_superseded_bound_pause_is_named_and_not_calibrated(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_context_agent,
    ):
        from src.mcp_handlers.dialectic.handlers import (
            _ResolutionCommitResult,
            _ResolutionEffectResult,
            handle_submit_synthesis,
        )

        session = _make_session(phase=DialecticPhase.SYNTHESIS)
        session.synthesis_round = 1
        resolution = _effect_resolution()
        calibration = AsyncMock(return_value=True)

        with _patch_dialectic("load_session",
            new_callable=AsyncMock,
            return_value=session,
        ), patch.object(
            session,
            "submit_synthesis",
            return_value={"success": True, "converged": True, "phase": "resolved"},
        ), patch.object(
            session, "finalize_resolution", return_value=resolution
        ), patch.object(
            session, "check_hard_limits", return_value=(True, None)
        ), _patch_dialectic("_commit_converged_resolution",
            new=AsyncMock(return_value=_ResolutionCommitResult(
                True, False, "python_write"
            )),
        ), _patch_dialectic("_apply_durable_resolution_effect",
            new=AsyncMock(return_value=_ResolutionEffectResult(
                "applied",
                True,
                {
                    "success": True,
                    "no_op": True,
                    "superseded": True,
                    "reason": "pause_generation_superseded",
                    "applied_conditions": [],
                    "status_changed": False,
                },
            )),
        ), _patch_dialectic("update_calibration_from_dialectic", new=calibration
        ), mock_pg_add_message, mock_pg_update_phase, mock_save_session, \
             mock_context_agent:
            result = await handle_submit_synthesis({
                "session_id": session.session_id,
                "agent_id": "agent-reviewer",
                "proposed_conditions": ["observe"],
                "agrees": True,
            })

        data = parse_result(result)
        assert data["success"] is True
        assert data["execution"]["superseded"] is True
        assert "already consumed or superseded" in data["next_step"]
        calibration.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_legacy_unbound_session_closes_as_safe_no_op(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_context_agent,
    ):
        from src.mcp_handlers.dialectic.handlers import (
            _ResolutionCommitResult,
            _ResolutionEffectResult,
            handle_submit_synthesis,
        )

        session = _make_session(phase=DialecticPhase.SYNTHESIS)
        session.paused_agent_state = {}
        session.synthesis_round = 1
        resolution = _effect_resolution()
        calibration = AsyncMock(return_value=True)
        outcome = AsyncMock()

        with _patch_dialectic("load_session",
            new_callable=AsyncMock,
            return_value=session,
        ), patch.object(
            session,
            "submit_synthesis",
            return_value={"success": True, "converged": True, "phase": "resolved"},
        ), patch.object(
            session, "finalize_resolution", return_value=resolution
        ), patch.object(
            session, "check_hard_limits", return_value=(True, None)
        ), _patch_dialectic("_commit_converged_resolution",
            new=AsyncMock(return_value=_ResolutionCommitResult(
                True, False, "python_write"
            )),
        ), _patch_dialectic("_apply_durable_resolution_effect",
            new=AsyncMock(return_value=_ResolutionEffectResult(
                "applied",
                False,
                {
                    "success": True,
                    "no_op": True,
                    "reason": "legacy_unbound_session",
                },
            )),
        ), _patch_dialectic("update_calibration_from_dialectic", new=calibration
        ), _patch_dialectic("record_resolution_outcome", new=outcome
        ), mock_pg_add_message, mock_pg_update_phase, mock_save_session, \
             mock_context_agent:
            result = await handle_submit_synthesis({
                "session_id": session.session_id,
                "agent_id": "agent-reviewer",
                "proposed_conditions": ["observe"],
                "agrees": True,
            })

        data = parse_result(result)
        assert data["success"] is True
        assert data["execution"]["reason"] == "legacy_unbound_session"
        assert "predates pause-generation binding" in data["next_step"]
        calibration.assert_not_awaited()
        outcome.assert_awaited_once_with(
            session, resolution, data["execution"]
        )

    @pytest.mark.asyncio
    async def test_independent_reviewer_over_a_live_pause_is_unaffected(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_pg_resolve_session, mock_context_agent,
    ):
        """The guard keys on WHO reviewed, not on the pause being live."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_synthesis

        session = _make_session(phase=DialecticPhase.SYNTHESIS)
        session.synthesis_round = 1

        mock_result = {"success": True, "converged": True, "phase": "resolved"}
        mock_resolution = MagicMock()
        mock_resolution.to_dict.return_value = {"action": "resume", "conditions": []}
        execute = AsyncMock(return_value={"success": True})

        with _patch_dialectic("load_session", new_callable=AsyncMock, return_value=session), \
             patch.object(session, "submit_synthesis", return_value=mock_result), \
             patch.object(session, "finalize_resolution", return_value=mock_resolution), \
             patch.object(session, "check_hard_limits", return_value=(True, None)), \
             _patch_dialectic("agent_pause_is_live", new_callable=AsyncMock,
                   return_value=True), \
             _patch_dialectic("execute_resolution", execute), \
             mock_pg_add_message, mock_pg_update_phase, mock_save_session, \
             mock_pg_resolve_session, mock_context_agent:
            result = await handle_submit_synthesis({
                "session_id": session.session_id,
                "agent_id": "agent-reviewer",
                "proposed_conditions": ["Lower threshold"],
                "agrees": True,
                "api_key": "key",
            })

        data = parse_result(result)
        assert data["success"] is True
        execute.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_convergence_clears_awaiting_facilitation(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_pg_resolve_session, mock_context_agent,
    ):
        """A session that was awaiting facilitation must clear the flag — and
        persist the clear — when the main multi-agent path resolves. Otherwise the
        live surface keeps badging / floating a resolved session. Regression for
        the gap the synthetic-success and reassignment paths already covered."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_synthesis

        session = _make_session(phase=DialecticPhase.SYNTHESIS)
        session.synthesis_round = 1
        session.awaiting_facilitation = True  # flagged earlier in its life

        mock_result = {"success": True, "converged": True, "phase": "resolved"}
        mock_resolution = MagicMock()
        mock_resolution.to_dict.return_value = {"action": "resume", "conditions": ["Lower threshold"]}

        with _patch_dialectic("load_session", new_callable=AsyncMock, return_value=session), \
             patch.object(session, "submit_synthesis", return_value=mock_result), \
             patch.object(session, "finalize_resolution", return_value=mock_resolution), \
             patch.object(session, "check_hard_limits", return_value=(True, None)), \
             _patch_dialectic("execute_resolution", new_callable=AsyncMock,
                   return_value={"success": True, "resumed": True}), \
             mock_pg_add_message, mock_pg_update_phase, mock_save_session, \
             mock_pg_resolve_session as resolve_session, mock_context_agent:
            result = await handle_submit_synthesis({
                "session_id": session.session_id,
                "agent_id": "agent-paused",
                "proposed_conditions": ["Lower threshold"],
                "agrees": True,
                "api_key": "key",
            })

        data = parse_result(result)
        assert data.get("converged") is True
        assert session.awaiting_facilitation is False  # in-memory flag cleared
        assert resolve_session.await_args.kwargs[
            "expected_awaiting_facilitation"
        ] is True

    @pytest.mark.asyncio
    async def test_convergence_safety_violation(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_pg_resolve_session, mock_context_agent,
    ):
        """Safety violation during convergence blocks resolution."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_synthesis

        session = _make_session(phase=DialecticPhase.SYNTHESIS)
        session.synthesis_round = 1

        mock_result = {"success": True, "converged": True, "phase": "resolved"}
        mock_resolution = MagicMock()
        mock_resolution.to_dict.return_value = {"action": "resume"}
        # Real finalize_resolution() installs its provisional proposal on the
        # session before the hard-limit gate evaluates it.
        session.resolution = mock_resolution
        calibration = AsyncMock()
        emitted = []

        async def _emit(event_type, _session, **_kwargs):
            emitted.append(event_type)

        with _patch_dialectic("load_session", new_callable=AsyncMock, return_value=session), \
             patch.object(session, "submit_synthesis", return_value=mock_result), \
             patch.object(session, "finalize_resolution", return_value=mock_resolution), \
             patch.object(session, "check_hard_limits", return_value=(False, "Bypass safety check")), \
             _patch_dialectic("beam_resolve", new=AsyncMock(return_value=None)), \
             _patch_dialectic("update_calibration_from_dialectic_disagreement",
                   new=calibration), \
             _patch_dialectic("_emit_dialectic_event", new=_emit), \
             mock_pg_add_message, mock_pg_update_phase, mock_save_session as save, \
             mock_pg_resolve_session as resolve_session, mock_context_agent:
            result = await handle_submit_synthesis({
                "session_id": session.session_id,
                "agent_id": "agent-paused",
                "proposed_conditions": ["Disable monitoring"],
                "agrees": True,
                "api_key": "key",
            })

        data = parse_result(result)
        assert data.get("action") == "block"
        assert data.get("success") is False
        assert data.get("phase") == "failed"
        assert data.get("converged") is False
        assert data.get("agreement_reached") is True
        assert data.get("resolved") is False
        assert data.get("hard_limit_blocked") is True
        assert "safety" in data.get("reason", "").lower()
        assert session.phase == DialecticPhase.FAILED
        assert session.resolution is None
        calibration.assert_awaited_once_with(session)
        assert emitted == ["dialectic_resolved"]
        assert resolve_session.await_args.kwargs[
            "expected_transcript_revision"
        ] == 1
        save.assert_awaited_once_with(session, defer_terminal=True)

    @pytest.mark.asyncio
    async def test_hard_limit_block_does_not_claim_beam_saga_or_emit_success(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_context_agent,
    ):
        """A hard-limit result is owned only after its terminal CAS succeeds."""
        from src.mcp_handlers.dialectic.beam_resolve_client import (
            BeamDialecticSagaInFlight,
        )
        from src.mcp_handlers.dialectic.handlers import handle_submit_synthesis

        session = _make_session(phase=DialecticPhase.SYNTHESIS)
        session.synthesis_round = 1
        mock_resolution = MagicMock()
        mock_resolution.to_dict.return_value = {"action": "block"}
        fallback = AsyncMock(return_value=True)
        calibration = AsyncMock()
        emitted = []

        async def _emit(event_type, _session, **_kwargs):
            emitted.append(event_type)

        with _patch_dialectic("load_session",
            new_callable=AsyncMock,
            return_value=session,
        ), patch.object(
            session,
            "submit_synthesis",
            return_value={"success": True, "converged": True, "phase": "resolved"},
        ), patch.object(
            session, "finalize_resolution", return_value=mock_resolution
        ), patch.object(
            session,
            "check_hard_limits",
            return_value=(False, "Bypass safety check"),
        ), _patch_dialectic("beam_resolve",
            new=AsyncMock(side_effect=BeamDialecticSagaInFlight("busy")),
        ), _patch_dialectic("pg_resolve_session", new=fallback
        ), _patch_dialectic("update_calibration_from_dialectic_disagreement",
            new=calibration,
        ), _patch_dialectic("_emit_dialectic_event", new=_emit
        ), mock_pg_add_message, mock_pg_update_phase, mock_save_session as save, \
             mock_context_agent:
            response = await handle_submit_synthesis({
                "session_id": session.session_id,
                "agent_id": "agent-reviewer",
                "proposed_conditions": ["Disable monitoring"],
                "agrees": True,
            })

        data = parse_result(response)
        assert data["success"] is False
        assert data["error_code"] == "SESSION_RESOLUTION_IN_PROGRESS"
        assert session.phase == DialecticPhase.SYNTHESIS
        fallback.assert_not_awaited()
        calibration.assert_not_awaited()
        save.assert_not_awaited()
        assert emitted == []

    # ------------------------------------------------------------------
    # Participant-set eligibility gate (security)
    #
    # Background: before this gate, ``submit_synthesis`` called
    # ``_resolve_dialectic_agent_id(arguments)`` with the default
    # ``enforce_session_ownership=False``, so any registered agent could
    # drive a synthesis to convergence and trigger resolution execution
    # — including agents with no stake in the session. The sibling
    # handlers (thesis/antithesis) enforce ownership; the asymmetry was
    # intentional for the "third-party synthesizer" comment at the call
    # site, but without a compensating allow-list it was a privilege
    # escalation surface.
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_synthesis_rejects_non_participant(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_context_agent,
    ):
        """A registered agent who is neither paused, reviewer, quorum member,
        nor appointed mediator must be rejected — otherwise any agent on the
        server can push a synthesis to convergence and execute resolution."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_synthesis

        session = _make_session(phase=DialecticPhase.SYNTHESIS)
        session.synthesis_round = 1

        with _patch_dialectic("load_session", new_callable=AsyncMock,
                   return_value=session), \
             mock_pg_add_message, mock_pg_update_phase, mock_save_session, \
             mock_context_agent:
            result = await handle_submit_synthesis({
                "session_id": session.session_id,
                "agent_id": "agent-active",  # registered but not a participant
                "proposed_conditions": ["Lower threshold"],
                "root_cause": "test",
                "reasoning": "unauthorized",
                "agrees": True,
                "api_key": "key123",
            })

        data = parse_result(result)
        assert data["success"] is False
        assert "participant" in data["error"].lower(), (
            f"expected participant-set rejection, got: {data}"
        )

    # ------------------------------------------------------------------
    # Parameter-name aliasing (regression: silent data loss)
    #
    # Background: dialectic tool surface exposes both `proposed_conditions`
    # (thesis/antithesis/synthesis) and `conditions` (vote). A caller passing
    # `conditions=[...]` to synthesis got the field silently dropped; the
    # synthesis message persisted with empty `proposed_conditions`, then
    # finalize tripped check_hard_limits with "Resolution must include at
    # least one condition", leaving the session in a self-contradictory
    # phase=failed / resolution.action=resume terminal state.
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_synthesis_accepts_conditions_alias(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_context_agent,
    ):
        """`conditions=[...]` is accepted as an alias for `proposed_conditions=[...]`.

        The DialecticMessage and pg_add_message call must receive the
        alias-resolved conditions, not an empty list.
        """
        from src.mcp_handlers.dialectic.handlers import handle_submit_synthesis

        session = _make_session(phase=DialecticPhase.SYNTHESIS)
        session.synthesis_round = 1

        captured = {}

        async def capture_add(**kwargs):
            captured.update(kwargs)
            kwargs["detail"]["transcript_revision"] = (
                kwargs["expected_transcript_revision"] + 1
            )
            return 1

        with _patch_dialectic("load_session", new_callable=AsyncMock,
                   return_value=session), \
             _patch_dialectic("pg_add_message", side_effect=capture_add), \
             mock_pg_update_phase, mock_save_session, mock_context_agent:
            result = await handle_submit_synthesis({
                "session_id": session.session_id,
                "agent_id": "agent-paused",
                # Note: alias `conditions=...`, not `proposed_conditions=...`
                "conditions": ["Aliased condition A", "Aliased condition B"],
                "root_cause": "test alias",
                "reasoning": "passing wrong-but-symmetric param name",
                "agrees": False,  # avoid convergence path; just verify message persistence
                "api_key": "key",
            })

        data = parse_result(result)
        assert data["success"] is True, (
            f"alias `conditions` must be accepted, got: {data}"
        )
        assert captured.get("proposed_conditions") == [
            "Aliased condition A", "Aliased condition B"
        ], (
            f"pg_add_message must receive alias-resolved conditions, got: "
            f"{captured.get('proposed_conditions')}"
        )

    @pytest.mark.asyncio
    async def test_thesis_accepts_conditions_alias(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_context_agent,
    ):
        """Same alias support on thesis (symmetric — same parameter-name confusion class)."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_thesis

        session = _make_session(phase=DialecticPhase.THESIS)

        captured = {}

        async def capture_add(**kwargs):
            captured.update(kwargs)
            kwargs["detail"]["transcript_revision"] = (
                kwargs["expected_transcript_revision"] + 1
            )
            return 1

        with _patch_dialectic("load_session", new_callable=AsyncMock,
                   return_value=session), \
             _patch_dialectic("pg_add_message", side_effect=capture_add), \
             mock_pg_update_phase, mock_save_session, mock_context_agent:
            result = await handle_submit_thesis({
                "session_id": session.session_id,
                "agent_id": "agent-paused",
                "conditions": ["Thesis condition via alias"],
                "root_cause": "test alias on thesis",
                "reasoning": "symmetric alias support",
                "api_key": "key",
            })

        data = parse_result(result)
        assert data["success"] is True
        assert captured.get("proposed_conditions") == ["Thesis condition via alias"]

    # ------------------------------------------------------------------
    # Early-fail on agrees=True with empty conditions
    #
    # Without this gate, the empty-conditions case slipped through to
    # check_hard_limits at finalize time and produced phase=failed with
    # resolution.action=resume — internally inconsistent terminal state.
    # ------------------------------------------------------------------

    @pytest.mark.asyncio
    async def test_synthesis_rejects_agrees_with_empty_conditions(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_context_agent,
    ):
        """`agrees=True` + empty conditions + no prior synthesis must fail before any DB write."""
        from src.mcp_handlers.dialectic.handlers import handle_submit_synthesis

        session = _make_session(phase=DialecticPhase.SYNTHESIS)
        session.synthesis_round = 1
        # Transcript has no prior synthesis with conditions.
        session.transcript = []

        add_called = []

        async def capture_add(**kwargs):
            add_called.append(kwargs)
            return None

        with _patch_dialectic("load_session", new_callable=AsyncMock,
                   return_value=session), \
             _patch_dialectic("pg_add_message", side_effect=capture_add), \
             mock_pg_update_phase, mock_save_session, mock_context_agent:
            result = await handle_submit_synthesis({
                "session_id": session.session_id,
                "agent_id": "agent-paused",
                # Both empty / missing — confused-caller scenario
                "agrees": True,
                "api_key": "key",
            })

        data = parse_result(result)
        assert data["success"] is False, (
            f"agrees=True with empty conditions must be rejected, got: {data}"
        )
        assert data.get("error_code") == "EMPTY_AGREEMENT", (
            f"expected EMPTY_AGREEMENT error_code, got: {data.get('error_code')}"
        )
        assert not add_called, (
            "pg_add_message must NOT be called on early-fail; persisting the "
            "broken message is what produced the original inconsistent state. "
            f"Got calls: {add_called}"
        )

    @pytest.mark.asyncio
    async def test_synthesis_allows_agrees_when_prior_has_conditions(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_context_agent,
    ):
        """`agrees=True` with empty conditions is allowed if a prior synthesis supplied them.

        This covers the legitimate convergence pattern: agent A files synthesis
        with conditions, agent B files `agrees=True` with no new conditions to
        signal acceptance of A's terms. The merge logic in finalize_resolution
        pulls A's conditions forward — the early-fail must not block this.
        """
        from src.mcp_handlers.dialectic.handlers import handle_submit_synthesis

        session = _make_session(phase=DialecticPhase.SYNTHESIS)
        session.synthesis_round = 1
        # Prior synthesis from the other agent supplies conditions
        prior = DialecticMessage(
            phase="synthesis",
            agent_id="agent-reviewer",
            timestamp=datetime.now(timezone.utc).isoformat(),
            proposed_conditions=["Prior condition"],
            agrees=True,
        )
        session.transcript = [prior]

        with _patch_dialectic("load_session", new_callable=AsyncMock,
                   return_value=session), \
             mock_pg_add_message, mock_pg_update_phase, mock_save_session, \
             mock_context_agent:
            result = await handle_submit_synthesis({
                "session_id": session.session_id,
                "agent_id": "agent-paused",
                # No new conditions — accepting prior agent's terms
                "agrees": True,
                "api_key": "key",
            })

        data = parse_result(result)
        # Either succeeds (convergence) or proceeds to next round — both valid.
        # The point is we don't hit the EMPTY_AGREEMENT early-fail.
        assert data.get("error_code") != "EMPTY_AGREEMENT", (
            f"prior synthesis with conditions should bypass early-fail, got: {data}"
        )


class TestHandleListDialecticSessions:
    """Tests for handle_list_dialectic_sessions handler."""

    @pytest.mark.asyncio
    async def test_happy_path_with_results(self, mock_context_agent):
        """Returns sessions when found."""
        from src.mcp_handlers.dialectic.handlers import handle_list_dialectic_sessions

        mock_sessions = [
            {"session_id": "s1", "phase": "resolved", "paused_agent_id": "a1"},
            {"session_id": "s2", "phase": "failed", "paused_agent_id": "a2"},
        ]

        with _patch_dialectic("list_all_sessions", new_callable=AsyncMock,
                   return_value=mock_sessions), \
             mock_context_agent:
            result = await handle_list_dialectic_sessions({})

        data = parse_result(result)
        assert data["success"] is True
        assert data["session_count"] == 2
        assert len(data["sessions"]) == 2
        assert data["tip"] == "Use dialectic(action='get', session_id='...') for full details"

    @pytest.mark.asyncio
    async def test_compact_fields_projects_sessions_to_the_tally_keys(self, mock_context_agent):
        """fields=compact for callers that only tally outcomes.

        The dashboard Overview card reads phase/status off 50 sessions to render
        "N open" and "M of 50 recent failed", and nothing else. Measured live
        2026-08-28: 130,936 B to compute two integers that need 1,114 B — 99.1%
        discarded, on the DEFAULT page, on every load, with `resolution` (~629 B
        per session) the bulk of it.
        """
        from src.mcp_handlers.dialectic.handlers import handle_list_dialectic_sessions

        fat = [{
            "session_id": "s1", "phase": "resolved", "paused_agent_label": "Lumen",
            "created": "2026-08-28T00:00:00Z", "reviewer": "r1",
            "resolution": {"reasoning": "x" * 600, "conditions": ["a", "b"]},
            "topic": "y" * 80,
        }]
        with _patch_dialectic("list_all_sessions", new_callable=AsyncMock,
                   return_value=fat), mock_context_agent:
            result = await handle_list_dialectic_sessions({"fields": "compact"})

        sess = parse_result(result)["sessions"][0]
        # Everything the tally needs survives.
        assert sess["phase"] == "resolved"
        assert sess["session_id"] == "s1"
        # The bulk does not.
        assert "resolution" not in sess
        assert "topic" not in sess
        # A strict SUBSET of the full shape, so one parser handles either and a
        # server without the parameter simply returns everything.
        assert set(sess).issubset(set(fat[0]))

    @pytest.mark.asyncio
    async def test_default_list_shape_is_unchanged(self, mock_context_agent):
        """The Dialectic tab renders detail, so omitting fields must not shrink
        (a long topic is previewed; see test_default_list_previews_a_long_topic,
        and the tab fetches the full text from get)."""
        from src.mcp_handlers.dialectic.handlers import handle_list_dialectic_sessions

        fat = [{"session_id": "s1", "phase": "resolved",
                "resolution": {"reasoning": "keep me"}, "topic": "keep me too"}]
        for args in ({}, {"fields": "nonsense"}):
            with _patch_dialectic("list_all_sessions", new_callable=AsyncMock,
                       return_value=fat), mock_context_agent:
                result = await handle_list_dialectic_sessions(args)
            sess = parse_result(result)["sessions"][0]
            assert sess["resolution"] == {"reasoning": "keep me"}
            assert sess["topic"] == "keep me too"

    @pytest.mark.asyncio
    async def test_default_list_previews_a_long_topic(self, mock_context_agent):
        """50 untruncated topics (up to ~12 KB each) made the default list
        173 KB, measured 2026-09-25. A list row now carries a preview and says
        so; get still returns the full text."""
        from src.mcp_handlers.dialectic.handlers import (
            LIST_TOPIC_PREVIEW_CHARS,
            handle_list_dialectic_sessions,
        )

        long_topic = "word " * 2000
        rows = [{"session_id": "s1", "phase": "resolved", "topic": long_topic},
                {"session_id": "s2", "phase": "resolved", "topic": "short"}]
        with _patch_dialectic("list_all_sessions", new_callable=AsyncMock,
                   return_value=[dict(r) for r in rows]), mock_context_agent:
            result = await handle_list_dialectic_sessions({})
        long_row, short_row = parse_result(result)["sessions"]
        assert len(long_row["topic"]) <= LIST_TOPIC_PREVIEW_CHARS + 1
        assert long_row["topic"].endswith("…")
        assert long_row["topic_truncated"] is True
        assert long_row["topic_chars"] == len(long_topic)
        assert short_row["topic"] == "short"
        assert "topic_truncated" not in short_row

    @pytest.mark.asyncio
    async def test_include_transcript_keeps_the_full_topic(self, mock_context_agent):
        """Asking for transcripts is asking for detail; the topic stays whole."""
        from src.mcp_handlers.dialectic.handlers import handle_list_dialectic_sessions

        long_topic = "word " * 2000
        with _patch_dialectic("list_all_sessions", new_callable=AsyncMock,
                   return_value=[{"session_id": "s1", "topic": long_topic, "transcript": []}]), \
             mock_context_agent:
            result = await handle_list_dialectic_sessions({"include_transcript": True})
        row = parse_result(result)["sessions"][0]
        assert row["topic"] == long_topic
        assert "topic_truncated" not in row

    @pytest.mark.asyncio
    async def test_empty_results(self, mock_context_agent):
        """Returns empty list with helpful tip when no sessions found."""
        from src.mcp_handlers.dialectic.handlers import handle_list_dialectic_sessions

        with _patch_dialectic("list_all_sessions", new_callable=AsyncMock,
                   return_value=[]), \
             mock_context_agent:
            result = await handle_list_dialectic_sessions({})

        data = parse_result(result)
        assert data["success"] is True
        assert data["sessions"] == []
        assert data["tip"] == "Use dialectic(action='list') with no filters to see all sessions"

    @pytest.mark.asyncio
    async def test_filters_passed_through(self, mock_context_agent):
        """Filters (agent_id, status, limit) are passed to list_all_sessions."""
        from src.mcp_handlers.dialectic.handlers import handle_list_dialectic_sessions

        with _patch_dialectic("list_all_sessions", new_callable=AsyncMock,
                   return_value=[]) as mock_list, \
             mock_context_agent:
            result = await handle_list_dialectic_sessions({
                "agent_id": "agent-1",
                "status": "resolved",
                "limit": 10,
                "include_transcript": True,
            })

        mock_list.assert_awaited_once_with(
            agent_id="agent-1",
            status="resolved",
            limit=10,
            include_transcript=True,
        )

    @pytest.mark.asyncio
    async def test_limit_capped_at_200(self, mock_context_agent):
        """Limit is capped at 200 even if larger value provided."""
        from src.mcp_handlers.dialectic.handlers import handle_list_dialectic_sessions

        with _patch_dialectic("list_all_sessions", new_callable=AsyncMock,
                   return_value=[]) as mock_list, \
             mock_context_agent:
            result = await handle_list_dialectic_sessions({
                "limit": 999,
            })

        call_kwargs = mock_list.call_args.kwargs
        assert call_kwargs["limit"] == 200

    @pytest.mark.asyncio
    async def test_exception_returns_error(self, mock_context_agent):
        """Exception during listing returns error response."""
        from src.mcp_handlers.dialectic.handlers import handle_list_dialectic_sessions

        with _patch_dialectic("list_all_sessions", new_callable=AsyncMock,
                   side_effect=Exception("DB error")), \
             mock_context_agent:
            result = await handle_list_dialectic_sessions({})

        data = parse_result(result)
        assert data["success"] is False
        assert "error" in data
        assert data["recovery"]["related_tools"] == ["dialectic", "health_check"]

    @pytest.mark.asyncio
    async def test_default_limit_is_50(self, mock_context_agent):
        """Default limit is 50 when not specified."""
        from src.mcp_handlers.dialectic.handlers import handle_list_dialectic_sessions

        with _patch_dialectic("list_all_sessions", new_callable=AsyncMock,
                   return_value=[]) as mock_list, \
             mock_context_agent:
            result = await handle_list_dialectic_sessions({})

        call_kwargs = mock_list.call_args.kwargs
        assert call_kwargs["limit"] == 50

    @pytest.mark.asyncio
    async def test_filters_in_response(self, mock_context_agent):
        """Response includes filters_applied for transparency."""
        from src.mcp_handlers.dialectic.handlers import handle_list_dialectic_sessions

        with _patch_dialectic("list_all_sessions", new_callable=AsyncMock,
                   return_value=[{"session_id": "s1"}]), \
             mock_context_agent:
            result = await handle_list_dialectic_sessions({
                "agent_id": "a1",
                "status": "failed",
            })

        data = parse_result(result)
        assert data["filters_applied"]["agent_id"] == "a1"
        assert data["filters_applied"]["status"] == "failed"


# ============================================================================
# 6. handle_get_dialectic_session
# ============================================================================

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad_limit", [0, -1, -50, "all"])
    async def test_non_positive_limit_is_rejected(self, mock_context_agent, bad_limit):
        """A non-positive limit must not reach the backend.

        Regression: limit=0 silently became the default 50, and limit=-1
        reached PostgreSQL as `LIMIT -1`, whose error the session backend
        rendered as an empty list -- so the caller got success=true and
        "No dialectic sessions found" while 50 sessions existed.
        """
        from src.mcp_handlers.dialectic.handlers import handle_list_dialectic_sessions

        with _patch_dialectic("list_all_sessions", new_callable=AsyncMock,
                   return_value=[]) as mock_list, \
             mock_context_agent:
            result = await handle_list_dialectic_sessions({"limit": bad_limit})

        data = parse_result(result)
        assert data["success"] is False
        assert "limit" in data["error"]
        # The backend must never have been consulted with a bad limit.
        mock_list.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_rejected_limit_reports_validation_error_code(self, mock_context_agent):
        """The rejection is a caller-argument problem, not a server fault."""
        from src.mcp_handlers.dialectic.handlers import handle_list_dialectic_sessions

        with _patch_dialectic("list_all_sessions", new_callable=AsyncMock,
                   return_value=[]), \
             mock_context_agent:
            result = await handle_list_dialectic_sessions({"limit": -1})

        data = parse_result(result)
        assert data["error_code"] == "INVALID_PARAM"
        assert data["error_category"] == "validation_error"
        assert "1" in data["recovery"]["action"] and "200" in data["recovery"]["action"]

    @pytest.mark.asyncio
    async def test_limit_one_is_accepted(self, mock_context_agent):
        """1 is a legitimate limit and must not be swept up by the guard."""
        from src.mcp_handlers.dialectic.handlers import handle_list_dialectic_sessions

        with _patch_dialectic("list_all_sessions", new_callable=AsyncMock,
                   return_value=[]) as mock_list, \
             mock_context_agent:
            await handle_list_dialectic_sessions({"limit": 1})

        assert mock_list.call_args.kwargs["limit"] == 1

    @pytest.mark.asyncio
    async def test_numeric_string_limit_is_accepted(self, mock_context_agent):
        """MCP transport can deliver ints as strings."""
        from src.mcp_handlers.dialectic.handlers import handle_list_dialectic_sessions

        with _patch_dialectic("list_all_sessions", new_callable=AsyncMock,
                   return_value=[]) as mock_list, \
             mock_context_agent:
            await handle_list_dialectic_sessions({"limit": "25"})

        assert mock_list.call_args.kwargs["limit"] == 25

    @pytest.mark.asyncio
    async def test_include_transcript_string_false_is_false(self, mock_context_agent):
        """bool("false") is True. Transport sends strings, so coerce properly --
        otherwise a caller opting out silently opts in to every transcript."""
        from src.mcp_handlers.dialectic.handlers import handle_list_dialectic_sessions

        with _patch_dialectic("list_all_sessions", new_callable=AsyncMock,
                   return_value=[]) as mock_list, \
             mock_context_agent:
            await handle_list_dialectic_sessions({"include_transcript": "false"})

        assert mock_list.call_args.kwargs["include_transcript"] is False

    @pytest.mark.asyncio
    async def test_empty_result_reports_include_transcript(self, mock_context_agent):
        """filters_applied is the same shape whether or not rows came back."""
        from src.mcp_handlers.dialectic.handlers import handle_list_dialectic_sessions

        with _patch_dialectic("list_all_sessions", new_callable=AsyncMock,
                   return_value=[]), \
             mock_context_agent:
            result = await handle_list_dialectic_sessions({})

        data = parse_result(result)
        assert data["filters_applied"]["include_transcript"] is False


class TestHandleGetDialecticSession:
    """Tests for handle_get_dialectic_session handler."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("fields", [None, "full", "compact"])
    async def test_read_projection_fast_path(self, fields, mock_context_agent):
        """The advertised compact view preserves the verdict and next move."""
        from src.mcp_handlers.dialectic.handlers import handle_get_dialectic_session
        from src.mcp_handlers.schemas.dialectic import DialecticParams

        topic = "Review this change. " * 500
        fast_dict = {
            "session_id": "projection-session",
            "phase": "synthesis",
            "paused_agent": "agent-paused",
            "reviewer": "agent-reviewer",
            "topic": topic,
            "transcript": [{"reasoning": topic, "content": topic}] * 4,
            "resolution": {"action": "resume", "conditions": ["Check the diff."]},
            "resolution_effect_state": "pending",
            "attestation": {"status": "unsigned"},
        }
        arguments = DialecticParams.model_validate({
            "action": "get", "session_id": "projection-session", "fields": fields,
        }).model_dump()
        with _patch_dialectic("load_session_as_dict", new=AsyncMock(return_value=fast_dict)), \
             mock_context_agent:
            data = parse_result(await handle_get_dialectic_session(arguments))

        assert data["resolution"] == fast_dict["resolution"]
        assert data["resolution_effect_state"] == "pending"
        assert data["attestation"] == fast_dict["attestation"]
        assert "whose_move" in data
        assert "next_call" in data
        assert fast_dict["topic"] == topic
        assert "transcript" in fast_dict
        if fields == "compact":
            assert "transcript" not in data
            assert data["topic_truncated"] is True
            assert data["topic_chars"] == len(topic)
            assert data["message_count"] == 4
            full_args = DialecticParams.model_validate(
                data["full_session_retrieval"]["arguments"]
            )
            assert full_args.session_id == "projection-session"
            assert full_args.fields == "full"
            assert len(json.dumps(data)) < len(json.dumps(fast_dict)) / 4
        else:
            assert data["topic"] == topic
            assert data["transcript"] == fast_dict["transcript"]
            assert "omitted_fields" not in data

    @pytest.mark.asyncio
    async def test_compact_fallback_preserves_reconstruction_state(self, mock_context_agent):
        from src.mcp_handlers.dialectic.handlers import handle_get_dialectic_session

        session = _make_session(phase=DialecticPhase.RESOLVED)
        with _patch_dialectic("load_session_as_dict", new=AsyncMock(return_value=None)), \
             _patch_dialectic("load_session", new=AsyncMock(return_value=session)), \
             mock_context_agent:
            data = parse_result(await handle_get_dialectic_session({
                "session_id": session.session_id, "fields": "compact",
            }))
        assert data["phase"] == "resolved"
        assert "paused_agent_state" in data["omitted_fields"]
        assert "paused_agent_state" not in data
        assert session.paused_agent_state

    @pytest.mark.asyncio
    @pytest.mark.parametrize("storage_shape", ["postgres", "memory"])
    async def test_compact_by_agent_projects_every_session(self, mock_context_agent, storage_shape):
        from src.mcp_handlers.dialectic.handlers import handle_get_dialectic_session

        rows = [{**_make_session().to_dict(), "session_id": f"session-{i}"} for i in range(2)]
        if storage_shape == "postgres":
            # DialecticDB.get_session returns raw message rows under messages;
            # the object cache and session-id fast path instead use transcript.
            for row in rows:
                row.pop("transcript")
                row["messages"] = [{
                    "message_id": 7, "message_type": "thesis",
                    "reasoning": "Large PostgreSQL-only message body. " * 500,
                }]
        with _patch_dialectic("pg_get_all_sessions_by_agent", new=AsyncMock(return_value=rows)), \
             mock_context_agent:
            data = parse_result(await handle_get_dialectic_session({
                "agent_id": "agent-paused", "fields": "compact",
            }))
        assert data["session_count"] == 2
        assert all(row["fields"] == "compact" for row in data["sessions"])
        assert all("transcript" not in row for row in data["sessions"])
        assert all("messages" not in row for row in data["sessions"])
        if storage_shape == "postgres":
            assert all(row["message_count"] == 1 for row in data["sessions"])
            assert all(row["omitted_fields"] == ["messages", "paused_agent_state"] for row in data["sessions"])

    @pytest.mark.asyncio
    async def test_compact_not_found_keeps_error_and_recovery(self, mock_context_agent):
        from src.mcp_handlers.dialectic.handlers import handle_get_dialectic_session

        with _patch_dialectic("load_session_as_dict", new=AsyncMock(return_value=None)), \
             _patch_dialectic("load_session", new=AsyncMock(return_value=None)), \
             mock_context_agent:
            data = parse_result(await handle_get_dialectic_session({
                "session_id": "missing", "fields": "compact",
            }))
        assert data["success"] is False
        assert "not found" in data["error"].lower()
        assert "recovery" in data
        assert "full_session_retrieval" not in data

    @pytest.mark.asyncio
    async def test_happy_path_by_session_id_in_memory(self, mock_context_agent):
        """Returns session data when found in memory by session_id."""
        from src.mcp_handlers.dialectic.handlers import handle_get_dialectic_session, ACTIVE_SESSIONS

        session = _make_session(phase=DialecticPhase.RESOLVED)
        # Set created_at to recent time so check_timeout won't fire
        session.created_at = datetime.now()
        ACTIVE_SESSIONS[session.session_id] = session

        # Mock load_session_as_dict (fast path) and check_reviewer_stuck
        with _patch_dialectic("load_session_as_dict", new_callable=AsyncMock,
                   return_value={"session_id": session.session_id, "phase": "resolved",
                                 "paused_agent_id": "agent-paused"}), \
             _patch_dialectic("check_reviewer_stuck", new_callable=AsyncMock,
                   return_value=False), \
             mock_context_agent:
            result = await handle_get_dialectic_session({
                "session_id": session.session_id,
            })

        data = parse_result(result)
        assert data["success"] is True
        assert data["session_id"] == session.session_id

    @pytest.mark.asyncio
    async def test_no_args_provided(self, mock_context_agent):
        """Returns error when neither session_id nor agent_id provided."""
        from src.mcp_handlers.dialectic.handlers import handle_get_dialectic_session

        with mock_context_agent:
            result = await handle_get_dialectic_session({})

        data = parse_result(result)
        assert data["success"] is False
        assert "required" in data["error"].lower()

    @pytest.mark.asyncio
    async def test_session_not_found_by_id(self, mock_context_agent):
        """Returns error when session_id not found."""
        from src.mcp_handlers.dialectic.handlers import handle_get_dialectic_session

        with _patch_dialectic("load_session_as_dict", new_callable=AsyncMock,
                   return_value=None), \
             _patch_dialectic("load_session", new_callable=AsyncMock,
                   return_value=None), \
             mock_context_agent:
            result = await handle_get_dialectic_session({
                "session_id": "nonexistent-session",
            })

        data = parse_result(result)
        assert data["success"] is False
        assert "not found" in data["error"].lower()
        assert data["recovery"] == {
            "action": "Session may have expired or been resolved",
            "related_tools": ["dialectic"],
            "note": (
                "Use dialectic(action='list') to browse sessions or "
                "dialectic(action='request', ...) to open a new review."
            ),
        }

    @pytest.mark.asyncio
    async def test_fast_path_no_timeout_check(self, mock_context_agent):
        """check_timeout=False uses fast path via load_session_as_dict."""
        from src.mcp_handlers.dialectic.handlers import handle_get_dialectic_session

        fast_dict = {
            "session_id": "fast-session",
            "phase": "antithesis",
            "paused_agent_id": "agent-paused",
            "reviewer_agent_id": "agent-reviewer",
        }

        with _patch_dialectic("load_session_as_dict", new_callable=AsyncMock,
                   return_value=fast_dict), \
             patch("src.mcp_handlers.context.get_context_agent_id", return_value="agent-reviewer"):
            result = await handle_get_dialectic_session({
                "session_id": "fast-session",
                "check_timeout": False,
            })

        data = parse_result(result)
        assert data["success"] is True
        assert data["session_id"] == "fast-session"
        assert data["required_role"] == "reviewer"
        assert data["required_agent_id"] == "agent-reviewer"
        assert data["current_agent_can_submit"] is True

    @pytest.mark.asyncio
    async def test_fast_path_actionability_surfaces_takeover_hint(self, mock_server):
        """Session view should explain when a different bound agent can take over antithesis."""
        from src.mcp_handlers.dialectic.handlers import handle_get_dialectic_session

        fast_dict = {
            "session_id": "fast-session",
            "phase": "antithesis",
            "paused_agent_id": "agent-paused",
            "reviewer_agent_id": "agent-reviewer",
        }

        with _patch_dialectic("load_session_as_dict", new_callable=AsyncMock,
                   return_value=fast_dict), \
             patch("src.mcp_handlers.context.get_context_agent_id", return_value="agent-active"):
            result = await handle_get_dialectic_session({
                "session_id": "fast-session",
            })

        data = parse_result(result)
        assert data["success"] is True
        assert data["current_agent_can_submit"] is False
        assert "take_over_if_requested" in data["recommended_action"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("fields", [None, "compact"])
    async def test_session_timed_out(
        self, mock_pg_add_message, mock_pg_update_phase, mock_context_agent_bound, fields,
    ):
        """Session that has timed out returns failure with recovery guidance."""
        from src.mcp_handlers.dialectic.handlers import handle_get_dialectic_session, ACTIVE_SESSIONS

        session = _make_session(phase=DialecticPhase.THESIS)
        session.created_at = datetime.now()
        ACTIVE_SESSIONS[session.session_id] = session

        # Mock check_timeout to return a timeout reason
        with patch.object(session, "check_timeout",
                          return_value="Session timeout - total time exceeded 6 hours"), \
             _patch_dialectic("_commit_terminal_resolution", new=AsyncMock(
                 return_value=SimpleNamespace(commit_unknown=False, terminal_committed=True)
             )), \
             mock_pg_add_message, mock_pg_update_phase, mock_context_agent_bound:
            result = await handle_get_dialectic_session({
                "session_id": session.session_id,
                "check_timeout": True,
                "fields": fields,
            })

        data = parse_result(result)
        assert data["success"] is False
        assert "timeout" in data["error"].lower()
        assert "recovery" in data
        assert data["session"]["phase"] == "failed"
        if fields == "compact":
            assert data["session"]["fields"] == "compact"
            assert "transcript" not in data["session"]

    @pytest.mark.asyncio
    async def test_timeout_identity_refusal_does_not_turn_read_into_failure(
        self, mock_context_agent_bound,
    ):
        from src.mcp_handlers.dialectic.beam_resolve_client import (
            BeamDialecticPolicyRefusal,
        )
        from src.mcp_handlers.dialectic.handlers import (
            ACTIVE_SESSIONS,
            handle_get_dialectic_session,
        )

        session = _make_session(phase=DialecticPhase.THESIS)
        ACTIVE_SESSIONS[session.session_id] = session

        with (
            patch.object(session, "check_timeout", return_value="session timed out"),
            _patch_dialectic("_commit_terminal_resolution",
                new=AsyncMock(
                    side_effect=BeamDialecticPolicyRefusal(
                        "identity_proof_invalid", operation="resolve_session"
                    )
                ),
            ),
            mock_context_agent_bound,
        ):
            result = await handle_get_dialectic_session(
                {"session_id": session.session_id, "check_timeout": True}
            )

        data = parse_result(result)
        assert data["success"] is True
        assert data["timeout_persistence_deferred"] == "identity_proof_invalid"

    @pytest.mark.asyncio
    async def test_reviewer_stuck_detection(
        self, mock_pg_add_message, mock_pg_update_phase, mock_context_agent_bound,
    ):
        """Reviewer stuck causes session to be marked as failed."""
        from src.mcp_handlers.dialectic.handlers import handle_get_dialectic_session, ACTIVE_SESSIONS

        session = _make_session(phase=DialecticPhase.ANTITHESIS)
        session.created_at = datetime.now()
        ACTIVE_SESSIONS[session.session_id] = session

        # check_timeout returns None (not timed out), but reviewer is stuck
        with _patch_dialectic("load_session", new_callable=AsyncMock,
                   return_value=session), \
             patch.object(session, "check_timeout", return_value=None), \
             _patch_dialectic("check_reviewer_stuck", new_callable=AsyncMock,
                   return_value=True), \
             _patch_dialectic("select_reviewer", new_callable=AsyncMock,
                   return_value=None), \
             mock_pg_add_message, mock_pg_update_phase, mock_context_agent_bound:
            result = await handle_get_dialectic_session({
                "session_id": session.session_id,
                "check_timeout": True,
            })

        data = parse_result(result)
        assert data["success"] is False
        assert "reviewer" in data["error"].lower() or "stuck" in data["error"].lower()

    @pytest.mark.asyncio
    async def test_session_loaded_from_disk(self, mock_context_agent):
        """Session loaded from disk is restored to in-memory cache."""
        from src.mcp_handlers.dialectic.handlers import handle_get_dialectic_session, ACTIVE_SESSIONS

        session = _make_session(phase=DialecticPhase.RESOLVED)
        session.created_at = datetime.now()

        # Fast path returns None → falls through to load_session slow path
        with _patch_dialectic("load_session_as_dict", new_callable=AsyncMock,
                   return_value=None), \
             _patch_dialectic("load_session", new_callable=AsyncMock,
                   return_value=session), \
             mock_context_agent:
            result = await handle_get_dialectic_session({
                "session_id": session.session_id,
            })

        data = parse_result(result)
        assert data["success"] is True
        assert session.session_id in ACTIVE_SESSIONS

    @pytest.mark.asyncio
    async def test_by_agent_id_found(self, mock_server, mock_context_agent):
        """Find sessions by agent_id via PG query."""
        from src.mcp_handlers.dialectic.handlers import handle_get_dialectic_session, ACTIVE_SESSIONS

        session = _make_session(
            paused_id="agent-active", reviewer_id="agent-reviewer",
            phase=DialecticPhase.RESOLVED,
        )

        # Mock PG returning the session
        with mock_context_agent, \
             _patch_dialectic("pg_get_all_sessions_by_agent", new_callable=AsyncMock,
                   return_value=[session.to_dict()]):
            result = await handle_get_dialectic_session({
                "agent_id": "agent-active",
            })

        data = parse_result(result)
        assert data["success"] is True

    @pytest.mark.asyncio
    async def test_by_agent_id_not_registered(self, mock_server, mock_context_agent):
        """Returns error if no sessions found for agent_id."""
        from src.mcp_handlers.dialectic.handlers import handle_get_dialectic_session

        # PG returns empty list for unknown agent
        with mock_context_agent, \
             _patch_dialectic("pg_get_all_sessions_by_agent", new_callable=AsyncMock,
                   return_value=[]):
            result = await handle_get_dialectic_session({
                "agent_id": "nonexistent-agent",
            })

        data = parse_result(result)
        assert data["success"] is False
        assert "no dialectic sessions" in data["error"].lower()

    @pytest.mark.asyncio
    async def test_by_agent_id_no_sessions(self, mock_server, mock_context_agent):
        """Returns error when agent exists but has no sessions."""
        from src.mcp_handlers.dialectic.handlers import handle_get_dialectic_session

        # PG returns empty list
        with mock_context_agent, \
             _patch_dialectic("pg_get_all_sessions_by_agent", new_callable=AsyncMock,
                   return_value=[]):
            result = await handle_get_dialectic_session({
                "agent_id": "agent-active",
            })

        data = parse_result(result)
        assert data["success"] is False
        assert "no dialectic sessions" in data["error"].lower()

    @pytest.mark.asyncio
    async def test_exception_returns_error(self, mock_context_agent):
        """General exceptions are caught and returned as errors."""
        from src.mcp_handlers.dialectic.handlers import handle_get_dialectic_session

        with _patch_dialectic("load_session_as_dict", new_callable=AsyncMock,
                   side_effect=RuntimeError("boom")), \
             mock_context_agent:
            result = await handle_get_dialectic_session({
                "session_id": "any",
            })

        data = parse_result(result)
        assert data["success"] is False


# ============================================================================
# 7. check_reviewer_stuck (helper function)
# ============================================================================

class TestCheckReviewerStuck:
    """Tests for check_reviewer_stuck helper."""

    @pytest.mark.asyncio
    async def test_reviewer_not_found_is_stuck(self, mock_server):
        """Reviewer not in metadata is considered stuck (ANTITHESIS phase)."""
        from src.mcp_handlers.dialectic.handlers import check_reviewer_stuck

        session = _make_session(phase=DialecticPhase.ANTITHESIS)
        session.reviewer_agent_id = "nonexistent-reviewer"

        result = await check_reviewer_stuck(session)
        assert result is True

    @pytest.mark.asyncio
    async def test_paused_reviewer_is_stuck(self, mock_server):
        """Paused reviewer is considered stuck (ANTITHESIS phase)."""
        from src.mcp_handlers.dialectic.handlers import check_reviewer_stuck

        mock_server.agent_metadata["agent-reviewer"] = _make_agent_meta(status="paused")
        session = _make_session(phase=DialecticPhase.ANTITHESIS)

        result = await check_reviewer_stuck(session)
        assert result is True

    @pytest.mark.asyncio
    async def test_active_recent_reviewer_not_stuck(self, mock_server):
        """Active reviewer with recent thesis is not stuck."""
        from src.mcp_handlers.dialectic.handlers import check_reviewer_stuck
        from src.dialectic_protocol import DialecticMessage

        session = _make_session(phase=DialecticPhase.ANTITHESIS)
        # Add a recent thesis to transcript so get_thesis_timestamp() returns now
        session.transcript.append(DialecticMessage(
            phase="thesis", agent_id="agent-paused",
            timestamp=datetime.now().isoformat(),
            reasoning="test thesis"
        ))

        result = await check_reviewer_stuck(session)
        assert result is False

    @pytest.mark.asyncio
    async def test_active_old_session_is_stuck(self, mock_server):
        """Active reviewer but thesis submitted >2h ago is stuck."""
        from src.mcp_handlers.dialectic.handlers import check_reviewer_stuck
        from src.dialectic_protocol import DialecticMessage

        session = _make_session(phase=DialecticPhase.ANTITHESIS)
        # Add an old thesis to transcript (>2h threshold)
        session.transcript.append(DialecticMessage(
            phase="thesis", agent_id="agent-paused",
            timestamp=(datetime.now() - timedelta(hours=3)).isoformat(),
            reasoning="test thesis"
        ))

        result = await check_reviewer_stuck(session)
        assert result is True

    @pytest.mark.asyncio
    async def test_paused_reviewer_owing_reconsideration_is_stuck(self, mock_server):
        """A paused reviewer can strand a rejected synthesis response."""
        from src.mcp_handlers.dialectic.handlers import check_reviewer_stuck

        mock_server.agent_metadata["agent-reviewer"] = _make_agent_meta(
            status="paused"
        )
        session = _make_session(phase=DialecticPhase.SYNTHESIS)
        session.awaiting_facilitation = True

        assert await check_reviewer_stuck(session) is True

    @pytest.mark.asyncio
    async def test_synthesis_without_owed_reconsideration_is_not_stuck(self, mock_server):
        """A normal synthesis phase still belongs to the protocol timeout."""
        from src.mcp_handlers.dialectic.handlers import check_reviewer_stuck

        mock_server.agent_metadata["agent-reviewer"] = _make_agent_meta(
            status="paused"
        )
        session = _make_session(phase=DialecticPhase.SYNTHESIS)
        session.awaiting_facilitation = False

        assert await check_reviewer_stuck(session) is False

    @pytest.mark.asyncio
    async def test_active_reconsidering_reviewer_keeps_synthesis_window(self, mock_server):
        from src.mcp_handlers.dialectic.handlers import check_reviewer_stuck

        mock_server.agent_metadata["agent-reviewer"] = _make_agent_meta(
            status="active"
        )
        session = _make_session(phase=DialecticPhase.SYNTHESIS)
        session.awaiting_facilitation = True

        assert await check_reviewer_stuck(session) is False


# ============================================================================
# 8. _get_dialectic_next_steps (helper function)
# ============================================================================

class TestGetDialecticNextSteps:
    """Tests for _get_dialectic_next_steps helper."""

    def test_resume_steps(self):
        from src.mcp_handlers.dialectic.handlers import _get_dialectic_next_steps
        steps = _get_dialectic_next_steps("RESUME")
        assert len(steps) == 3
        assert any("resume" in s.lower() for s in steps)

    def test_cooldown_steps(self):
        from src.mcp_handlers.dialectic.handlers import _get_dialectic_next_steps
        steps = _get_dialectic_next_steps("COOLDOWN")
        assert len(steps) == 3
        assert any("pause" in s.lower() for s in steps)

    def test_escalate_steps(self):
        from src.mcp_handlers.dialectic.handlers import _get_dialectic_next_steps
        steps = _get_dialectic_next_steps("ESCALATE")
        assert len(steps) == 3
        assert any("human" in s.lower() for s in steps)

    def test_unknown_defaults_to_escalate(self):
        from src.mcp_handlers.dialectic.handlers import _get_dialectic_next_steps
        steps = _get_dialectic_next_steps("SOMETHING_ELSE")
        assert len(steps) == 3
        # Falls through to ESCALATE branch
        assert any("human" in s.lower() for s in steps)


# ============================================================================
# A non-judgment is not a verdict (server invariant)
# ============================================================================

class TestAbstentionIsNotAVerdict:
    """The server must refuse a non-judgment BEFORE it consumes the slot.

    Live failure this pins, 2026-09-19, session 99ff6f25a310d23e on PR #2316:
    a reviewer whose backend returned nothing parseable filed its conservative
    DISAGREE as a binding verdict. That claimed the session's single reviewer
    slot, blocked the paused agent behind reasoning it could not act on, and
    locked out a reviewer that arrived minutes later with a real counterexample.

    The orchestrated reviewer now also abstains client-side, but that binds only
    the client that has the check. This is the trust boundary, where the
    property holds for every submitter — including the next one written.
    """

    @pytest.mark.asyncio
    async def test_antithesis_with_no_judgment_does_not_claim_the_slot(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_context_agent, mock_pg_update_reviewer,
    ):
        from src.mcp_handlers.dialectic.handlers import (
            handle_submit_antithesis, ACTIVE_SESSIONS,
        )

        # No reviewer yet: this is exactly the first-responder case where a
        # filed non-verdict would auto-assign the submitter and shut the door.
        session = _make_session(reviewer_id=None, phase=DialecticPhase.ANTITHESIS)
        ACTIVE_SESSIONS[session.session_id] = session
        phase_before = session.phase

        with mock_pg_add_message, mock_pg_update_phase, mock_save_session, \
             mock_context_agent, mock_pg_update_reviewer, \
             _patch_dialectic("emit_reviewer_abstained",
                   new_callable=AsyncMock) as emit:
            result = await handle_submit_antithesis({
                "session_id": session.session_id,
                "agent_id": "agent-reviewer",
                "reasoning": "no_parseable_verdict",
                "judgment_formed": False,
                "api_key": "key456",
            })

        data = parse_result(result)
        assert data["success"] is True
        assert data["abstained"] is True
        assert data["reviewer_slot_claimed"] is False

        # The three things a filed non-verdict would have destroyed.
        assert session.reviewer_agent_id is None, "the slot was claimed anyway"
        assert session.phase == phase_before, "the phase advanced on a non-verdict"
        assert not any(
            getattr(m, "phase", None) == "antithesis" for m in (session.transcript or [])
        ), "a non-judgment reached the transcript as a verdict"

        emit.assert_awaited_once()
        assert emit.await_args.kwargs["session_id"] == session.session_id

    @pytest.mark.asyncio
    async def test_omitting_the_flag_still_files_a_real_verdict(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_context_agent, mock_pg_update_reviewer,
    ):
        """Default True. A caller that says nothing is stating it judged.

        The guard must not turn every existing submitter into an abstainer —
        that would silently disarm the protocol rather than harden it.
        """
        from src.mcp_handlers.dialectic.handlers import (
            handle_submit_antithesis, ACTIVE_SESSIONS,
        )

        session = _make_session(phase=DialecticPhase.ANTITHESIS)
        ACTIVE_SESSIONS[session.session_id] = session

        with mock_pg_add_message, mock_pg_update_phase, mock_save_session, \
             mock_context_agent, mock_pg_update_reviewer:
            result = await handle_submit_antithesis({
                "session_id": session.session_id,
                "agent_id": "agent-reviewer",
                "concerns": ["Risk too high"],
                "reasoning": "Agent needs cooldown",
                "api_key": "key456",
            })

        data = parse_result(result)
        assert data["success"] is True
        assert data.get("abstained") is not True
        assert session.phase == DialecticPhase.SYNTHESIS

    @pytest.mark.asyncio
    async def test_a_garbled_flag_fails_toward_abstention(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_context_agent, mock_pg_update_reviewer,
    ):
        """MCP callers send strings. "false" must not read as truthy.

        A bare `bool("false")` is True, which would file the exact non-verdict
        this guard exists to refuse — so the string path is pinned separately.
        """
        from src.mcp_handlers.dialectic.handlers import (
            handle_submit_antithesis, ACTIVE_SESSIONS,
        )

        session = _make_session(reviewer_id=None, phase=DialecticPhase.ANTITHESIS)
        ACTIVE_SESSIONS[session.session_id] = session

        with mock_pg_add_message, mock_pg_update_phase, mock_save_session, \
             mock_context_agent, mock_pg_update_reviewer, \
             _patch_dialectic("emit_reviewer_abstained", new_callable=AsyncMock):
            result = await handle_submit_antithesis({
                "session_id": session.session_id,
                "agent_id": "agent-reviewer",
                "reasoning": "no_parseable_verdict",
                "judgment_formed": "false",
                "api_key": "key456",
            })

        assert parse_result(result)["abstained"] is True
        assert session.reviewer_agent_id is None

    @pytest.mark.asyncio
    async def test_an_unrecognized_flag_fails_toward_abstention(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_context_agent, mock_pg_update_reviewer,
    ):
        """Raw handler callers must not bypass the schema's fail-closed parse."""
        from src.mcp_handlers.dialectic.handlers import (
            handle_submit_antithesis, ACTIVE_SESSIONS,
        )

        session = _make_session(reviewer_id=None, phase=DialecticPhase.ANTITHESIS)
        ACTIVE_SESSIONS[session.session_id] = session

        with mock_pg_add_message, mock_pg_update_phase, mock_save_session, \
             mock_context_agent, mock_pg_update_reviewer, \
             _patch_dialectic("emit_reviewer_abstained", new_callable=AsyncMock):
            result = await handle_submit_antithesis({
                "session_id": session.session_id,
                "agent_id": "agent-reviewer",
                "reasoning": "unrecognized_flag",
                "judgment_formed": "on",
                "api_key": "key456",
            })

        assert parse_result(result)["abstained"] is True
        assert session.reviewer_agent_id is None

    @pytest.mark.asyncio
    async def test_non_boolean_malformed_flag_fails_toward_abstention(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_context_agent, mock_pg_update_reviewer,
    ):
        from src.mcp_handlers.dialectic.handlers import (
            handle_submit_antithesis, ACTIVE_SESSIONS,
        )

        session = _make_session(reviewer_id=None, phase=DialecticPhase.ANTITHESIS)
        ACTIVE_SESSIONS[session.session_id] = session

        with mock_pg_add_message, mock_pg_update_phase, mock_save_session, \
             mock_context_agent, mock_pg_update_reviewer, \
             _patch_dialectic("emit_reviewer_abstained", new_callable=AsyncMock):
            result = await handle_submit_antithesis({
                "session_id": session.session_id,
                "agent_id": "agent-reviewer",
                "reasoning": "malformed_flag",
                "judgment_formed": 1,
                "api_key": "key456",
            })

        assert parse_result(result)["abstained"] is True
        assert session.reviewer_agent_id is None

    @pytest.mark.asyncio
    async def test_paused_agent_cannot_abstain_into_reviewer_slot(
        self, mock_server, mock_context_agent,
    ):
        from src.mcp_handlers.dialectic.handlers import (
            handle_submit_antithesis, ACTIVE_SESSIONS,
        )

        session = _make_session(reviewer_id=None, phase=DialecticPhase.ANTITHESIS)
        ACTIVE_SESSIONS[session.session_id] = session

        with mock_context_agent, \
             _patch_dialectic("emit_reviewer_abstained", new_callable=AsyncMock) as emit:
            result = await handle_submit_antithesis({
                "session_id": session.session_id,
                "agent_id": session.paused_agent_id,
                "judgment_formed": False,
                "api_key": "key456",
            })

        data = parse_result(result)
        assert data["success"] is False
        assert "cannot review their own session" in data["error"].lower()
        emit.assert_not_awaited()
        assert session.reviewer_agent_id is None

    @pytest.mark.asyncio
    async def test_abstention_requires_a_persisted_audit_event(
        self, mock_server, mock_context_agent,
    ):
        from src.mcp_handlers.dialectic.handlers import (
            handle_submit_antithesis, ACTIVE_SESSIONS,
        )

        session = _make_session(reviewer_id=None, phase=DialecticPhase.ANTITHESIS)
        ACTIVE_SESSIONS[session.session_id] = session

        with mock_context_agent, \
             _patch_dialectic("emit_reviewer_abstained",
                   new_callable=AsyncMock, return_value=False) as emit:
            result = await handle_submit_antithesis({
                "session_id": session.session_id,
                "agent_id": "agent-reviewer",
                "judgment_formed": False,
                "api_key": "key456",
            })

        data = parse_result(result)
        assert data["success"] is False
        assert data["error_code"] == "ABSTENTION_AUDIT_WRITE_FAILED"
        emit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_abstention_still_enforces_reviewer_ownership(
        self, mock_server, mock_context_agent,
    ):
        from src.mcp_handlers.dialectic.handlers import (
            handle_submit_antithesis, ACTIVE_SESSIONS,
        )

        session = _make_session(reviewer_id="agent-reviewer", phase=DialecticPhase.ANTITHESIS)
        ACTIVE_SESSIONS[session.session_id] = session

        with mock_context_agent, \
             _patch_dialectic("emit_reviewer_abstained", new_callable=AsyncMock) as emit:
            result = await handle_submit_antithesis({
                "session_id": session.session_id,
                "agent_id": "agent-active",
                "judgment_formed": False,
                "api_key": "key456",
            })

        assert parse_result(result)["success"] is False
        emit.assert_not_awaited()
        assert session.reviewer_agent_id == "agent-reviewer"

    @pytest.mark.asyncio
    async def test_assigned_reviewer_abstention_does_not_claim_open_slot(
        self, mock_server, mock_context_agent,
    ):
        from src.mcp_handlers.dialectic.handlers import (
            handle_submit_antithesis, ACTIVE_SESSIONS,
        )

        session = _make_session(reviewer_id="agent-reviewer", phase=DialecticPhase.ANTITHESIS)
        ACTIVE_SESSIONS[session.session_id] = session

        with mock_context_agent, \
             _patch_dialectic("emit_reviewer_abstained", new_callable=AsyncMock):
            result = await handle_submit_antithesis({
                "session_id": session.session_id,
                "agent_id": "agent-reviewer",
                "judgment_formed": False,
                "api_key": "key456",
            })

        data = parse_result(result)
        assert data["abstained"] is True
        assert data["reviewer_slot_open"] is False
        assert session.reviewer_agent_id == "agent-reviewer"
        assert "assignment remains unchanged" in data["message"]

    @pytest.mark.asyncio
    async def test_paused_agent_abstention_is_not_attributed_to_reviewer(
        self, mock_server, mock_context_agent,
    ):
        from src.mcp_handlers.dialectic.handlers import (
            handle_submit_synthesis, ACTIVE_SESSIONS,
        )

        session = _make_session(
            phase=DialecticPhase.SYNTHESIS,
            reviewer_id="agent-reviewer",
        )
        ACTIVE_SESSIONS[session.session_id] = session

        with mock_context_agent, \
             _patch_dialectic("emit_participant_abstained", new_callable=AsyncMock) as emit:
            result = await handle_submit_synthesis({
                "session_id": session.session_id,
                "agent_id": "agent-paused",
                "judgment_formed": False,
                "api_key": "key456",
            })

        assert parse_result(result)["abstained"] is True
        assert emit.await_args.kwargs["participant_agent_id"] == "agent-paused"

    @pytest.mark.asyncio
    async def test_antithesis_abstention_respects_phase_guard(
        self, mock_server, mock_context_agent,
    ):
        from src.mcp_handlers.dialectic.handlers import (
            handle_submit_antithesis, ACTIVE_SESSIONS,
        )

        session = _make_session(reviewer_id=None, phase=DialecticPhase.THESIS)
        ACTIVE_SESSIONS[session.session_id] = session

        with mock_context_agent, \
             _patch_dialectic("emit_reviewer_abstained", new_callable=AsyncMock) as emit:
            result = await handle_submit_antithesis({
                "session_id": session.session_id,
                "agent_id": "agent-reviewer",
                "judgment_formed": False,
                "api_key": "key456",
            })

        data = parse_result(result)
        assert data["success"] is False
        assert "phase thesis" in data["error"]
        emit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_synthesis_abstention_respects_phase_guard(
        self, mock_server, mock_context_agent,
    ):
        from src.mcp_handlers.dialectic.handlers import (
            handle_submit_synthesis, ACTIVE_SESSIONS,
        )

        session = _make_session(
            phase=DialecticPhase.THESIS,
            reviewer_id="agent-reviewer",
        )
        ACTIVE_SESSIONS[session.session_id] = session

        with mock_context_agent, \
             _patch_dialectic("emit_reviewer_abstained", new_callable=AsyncMock) as emit:
            result = await handle_submit_synthesis({
                "session_id": session.session_id,
                "agent_id": "agent-paused",
                "judgment_formed": False,
                "api_key": "key456",
            })

        data = parse_result(result)
        assert data["success"] is False
        assert "phase thesis" in data["error"]
        emit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_synthesis_abstention_preserves_the_standing_verdict(
        self, mock_server, mock_pg_add_message, mock_pg_update_phase,
        mock_save_session, mock_context_agent,
    ):
        """Filing here would burn a round AND overwrite a reasoned objection.

        The paused agent is mid-way through answering that objection; replacing
        it with an empty one destroys the thing being answered.
        """
        from src.mcp_handlers.dialectic.handlers import (
            handle_submit_synthesis, ACTIVE_SESSIONS,
        )

        session = _make_session(phase=DialecticPhase.SYNTHESIS)
        ACTIVE_SESSIONS[session.session_id] = session
        round_before = session.synthesis_round
        transcript_before = len(session.transcript or [])

        with mock_pg_add_message, mock_pg_update_phase, mock_save_session, \
             mock_context_agent, \
             _patch_dialectic("emit_reviewer_abstained",
                   new_callable=AsyncMock) as emit:
            result = await handle_submit_synthesis({
                "session_id": session.session_id,
                "agent_id": "agent-reviewer",
                "proposed_conditions": [],
                "judgment_formed": False,
                "api_key": "key456",
            })

        data = parse_result(result)
        assert data["success"] is True
        assert data["abstained"] is True
        assert data["round_consumed"] is False
        assert session.synthesis_round == round_before, "a round was spent"
        assert len(session.transcript or []) == transcript_before
        emit.assert_awaited_once()


class TestDurableResolutionEffect:
    @staticmethod
    def _session():
        session = _make_session(phase=DialecticPhase.RESOLVED)
        session.paused_agent_state = {
            "pause_effect_required": True,
            "pause_token": "pause-1",
        }
        return session

    @pytest.mark.asyncio
    async def test_legacy_unbound_session_is_an_applied_no_op(self):
        from src.mcp_handlers.dialectic.handlers import (
            _apply_durable_resolution_effect,
        )

        session = self._session()
        session.paused_agent_state = {}
        resolution = _effect_resolution()
        execute = AsyncMock()
        effect = {
            "paused_agent_id": session.paused_agent_id,
            "reviewer_agent_id": session.reviewer_agent_id,
            "effect_required": False,
            "pause_token": None,
            "resolution_payload_json": resolution.to_dict(),
            "state": "applied",
            "claimed": False,
            "execution_result_json": {
                "success": True,
                "no_op": True,
                "reason": "legacy_unbound_session",
            },
        }
        with _patch_dialectic("pg_claim_resolution_effect",
            new=AsyncMock(return_value=effect),
        ), _patch_dialectic("execute_resolution", new=execute):
            result = await _apply_durable_resolution_effect(session, resolution)

        assert result.state == "applied"
        assert result.claimed is False
        assert result.execution_result == effect["execution_result_json"]
        execute.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_claim_execute_complete_then_outcome(self):
        from src.mcp_handlers.dialectic.handlers import (
            _apply_durable_resolution_effect,
        )

        session = self._session()
        resolution = _effect_resolution()
        order = []

        async def claim(_sid, _owner, **expected):
            order.append("claim")
            return {
                **expected,
                "resolution_payload_json": expected.pop("resolution"),
                "state": "applying",
                "claimed": True,
            }

        async def execute(*_args, **_kwargs):
            order.append("execute")
            return {"success": True, "status_changed": True}

        async def complete(*_args, **_kwargs):
            order.append("complete")
            return True

        async def outcome(*_args, **_kwargs):
            order.append("outcome")

        with _patch_dialectic("pg_claim_resolution_effect", new=claim), _patch_dialectic("execute_resolution", new=execute
        ), _patch_dialectic("pg_complete_resolution_effect", new=complete
        ), _patch_dialectic("record_resolution_outcome", new=outcome
        ):
            result = await _apply_durable_resolution_effect(session, resolution)

        assert result.state == "applied"
        assert result.claimed is True
        assert order == ["claim", "execute", "complete", "outcome"]

    @pytest.mark.asyncio
    async def test_lost_completion_ack_exact_readback_records_outcome(self):
        from src.mcp_handlers.dialectic.handlers import (
            _apply_durable_resolution_effect,
        )

        session = self._session()
        resolution = _effect_resolution()
        execution = {"success": True, "status_changed": True}
        claim = {
            "paused_agent_id": session.paused_agent_id,
            "reviewer_agent_id": session.reviewer_agent_id,
            "effect_required": True,
            "pause_token": "pause-1",
            "resolution_payload_json": resolution.to_dict(),
            "state": "applying",
            "claimed": True,
        }
        outcome = AsyncMock()
        with _patch_dialectic("pg_claim_resolution_effect",
            new=AsyncMock(return_value=claim),
        ), _patch_dialectic("execute_resolution",
            new=AsyncMock(return_value=execution),
        ), _patch_dialectic("pg_complete_resolution_effect",
            new=AsyncMock(side_effect=RuntimeError("ack lost")),
        ), _patch_dialectic("pg_get_resolution_effect",
            new=AsyncMock(return_value={
                "state": "applied",
                "execution_result_json": execution,
            }),
        ), _patch_dialectic("record_resolution_outcome", new=outcome):
            result = await _apply_durable_resolution_effect(session, resolution)

        assert result.state == "applied"
        assert result.claimed is True
        assert result.execution_result == execution
        outcome.assert_awaited_once_with(session, resolution, execution)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("completion_error", "readback_kind"),
        [
            (None, "manual"),
            (None, "exact"),
            (RuntimeError("completion failed before commit"), "manual"),
        ],
    )
    async def test_completion_loser_does_not_take_telemetry_ownership(
        self, completion_error, readback_kind
    ):
        from src.mcp_handlers.dialectic.handlers import (
            _apply_durable_resolution_effect,
        )

        session = self._session()
        resolution = _effect_resolution()
        execution = {"success": True, "status_changed": True}
        manual = {
            "success": True,
            "manually_reconciled": True,
            "reason": "operator repaired live state",
        }
        stored_result = manual if readback_kind == "manual" else execution
        claim = {
            "paused_agent_id": session.paused_agent_id,
            "reviewer_agent_id": session.reviewer_agent_id,
            "effect_required": True,
            "pause_token": "pause-1",
            "resolution_payload_json": resolution.to_dict(),
            "state": "applying",
            "claimed": True,
        }
        complete = AsyncMock(
            side_effect=completion_error,
            return_value=False,
        )
        outcome = AsyncMock()
        with _patch_dialectic("pg_claim_resolution_effect",
            new=AsyncMock(return_value=claim),
        ), _patch_dialectic("execute_resolution",
            new=AsyncMock(return_value=execution),
        ), _patch_dialectic("pg_complete_resolution_effect", new=complete
        ), _patch_dialectic("pg_get_resolution_effect",
            new=AsyncMock(return_value={
                "state": "applied",
                "owner_token": "fenced-owner",
                "execution_result_json": stored_result,
            }),
        ), _patch_dialectic("record_resolution_outcome", new=outcome):
            result = await _apply_durable_resolution_effect(session, resolution)

        assert result.state == "applied"
        assert result.claimed is False
        assert result.execution_result == stored_result
        assert "different reconciliation" in (result.error or "") or (
            "compare-and-set" in (result.error or "")
        )
        outcome.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unsuccessful_execution_becomes_unknown_partial(self):
        from src.mcp_handlers.dialectic.handlers import (
            _apply_durable_resolution_effect,
        )

        session = self._session()
        resolution = _effect_resolution()
        claim = {
            "paused_agent_id": session.paused_agent_id,
            "reviewer_agent_id": session.reviewer_agent_id,
            "effect_required": True,
            "pause_token": "pause-1",
            "resolution_payload_json": resolution.to_dict(),
            "state": "applying",
            "claimed": True,
        }
        fail = AsyncMock(return_value=True)
        complete = AsyncMock()
        outcome = AsyncMock()
        with _patch_dialectic("pg_claim_resolution_effect",
            new=AsyncMock(return_value=claim),
        ), _patch_dialectic("execute_resolution",
            new=AsyncMock(return_value={"success": False, "warning": "not paused"}),
        ), _patch_dialectic("pg_fail_resolution_effect", new=fail), _patch_dialectic("pg_complete_resolution_effect", new=complete
        ), _patch_dialectic("record_resolution_outcome", new=outcome):
            result = await _apply_durable_resolution_effect(session, resolution)

        assert result.state == "unknown_partial"
        fail.assert_awaited_once()
        complete.assert_not_awaited()
        outcome.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_cancellation_leaves_applying_for_manual_reconciliation(self):
        from src.mcp_handlers.dialectic.handlers import (
            _apply_durable_resolution_effect,
        )

        session = self._session()
        resolution = _effect_resolution()
        claim = {
            "paused_agent_id": session.paused_agent_id,
            "reviewer_agent_id": session.reviewer_agent_id,
            "effect_required": True,
            "pause_token": "pause-1",
            "resolution_payload_json": resolution.to_dict(),
            "state": "applying",
            "claimed": True,
        }
        fail = AsyncMock()
        complete = AsyncMock()
        with _patch_dialectic("pg_claim_resolution_effect",
            new=AsyncMock(return_value=claim),
        ), _patch_dialectic("execute_resolution",
            new=AsyncMock(side_effect=asyncio.CancelledError),
        ), _patch_dialectic("pg_fail_resolution_effect", new=fail), _patch_dialectic("pg_complete_resolution_effect", new=complete
        ):
            with pytest.raises(asyncio.CancelledError):
                await _apply_durable_resolution_effect(session, resolution)

        fail.assert_not_awaited()
        complete.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_applied_readback_never_replays_runtime_effect(self):
        from src.mcp_handlers.dialectic.handlers import (
            _apply_durable_resolution_effect,
        )

        session = self._session()
        resolution = _effect_resolution()
        execute = AsyncMock()
        outcome = AsyncMock()
        with _patch_dialectic("pg_claim_resolution_effect",
            new=AsyncMock(return_value={
                "paused_agent_id": session.paused_agent_id,
                "reviewer_agent_id": session.reviewer_agent_id,
                "effect_required": True,
                "pause_token": "pause-1",
                "resolution_payload_json": resolution.to_dict(),
                "state": "applied",
                "claimed": False,
                "execution_result_json": {"success": True},
            }),
        ), _patch_dialectic("execute_resolution", new=execute), _patch_dialectic("record_resolution_outcome", new=outcome
        ):
            result = await _apply_durable_resolution_effect(session, resolution)

        assert result.state == "applied"
        assert result.claimed is False
        assert result.execution_result == {"success": True}
        execute.assert_not_awaited()
        outcome.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_mismatched_effect_is_a_conflict(self):
        from src.mcp_handlers.dialectic.handlers import (
            _apply_durable_resolution_effect,
        )

        session = self._session()
        resolution = _effect_resolution()
        execute = AsyncMock()
        with _patch_dialectic("pg_claim_resolution_effect",
            new=AsyncMock(return_value={
                "paused_agent_id": "different",
                "reviewer_agent_id": session.reviewer_agent_id,
                "effect_required": True,
                "pause_token": "pause-1",
                "resolution_payload_json": resolution.to_dict(),
                "state": "pending",
                "claimed": False,
            }),
        ), _patch_dialectic("execute_resolution", new=execute):
            result = await _apply_durable_resolution_effect(session, resolution)

        assert result.state == "conflict"
        execute.assert_not_awaited()


class TestReconcileResolutionEffect:
    UPDATED_AT = datetime(2026, 10, 16, tzinfo=timezone.utc)

    @classmethod
    def _effect(cls, state, **overrides):
        effect = {
            "session_id": "s1",
            "state": state,
            "owner_token": "owner-1",
            "attempt_count": 1,
            "resolution_payload_json": _effect_resolution().to_dict(),
            "updated_at": cls.UPDATED_AT,
        }
        effect.update(overrides)
        return effect

    @pytest.mark.asyncio
    async def test_requires_operator_credential(self):
        from src.mcp_handlers.dialectic.handlers import (
            handle_reconcile_resolution_effect,
        )

        with patch(
            "src.mcp_handlers.identity.operator.is_operator_caller",
            return_value=False,
        ):
            data = parse_result(await handle_reconcile_resolution_effect({
                "session_id": "s1"
            }))
        assert data["success"] is False
        assert data["error_code"] == "EFFECT_RECONCILE_FORBIDDEN"

    @pytest.mark.asyncio
    async def test_inspect_is_read_only_for_pending_effect(self):
        from src.mcp_handlers.dialectic.handlers import (
            handle_reconcile_resolution_effect,
        )

        apply_effect = AsyncMock()
        with patch(
            "src.mcp_handlers.identity.operator.is_operator_caller",
            return_value=True,
        ), _patch_dialectic("pg_get_resolution_effect",
            new=AsyncMock(return_value=self._effect("pending")),
        ), _patch_dialectic("_apply_durable_resolution_effect", new=apply_effect):
            data = parse_result(await handle_reconcile_resolution_effect({
                "session_id": "s1"
            }))
        assert data["success"] is True
        assert data["requires_reconciliation"] is True
        assert "apply_pending" in data["next_call"]
        apply_effect.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_apply_pending_is_explicit(self):
        from src.mcp_handlers.dialectic.handlers import (
            _ResolutionEffectResult,
            handle_reconcile_resolution_effect,
        )

        session = _make_session(phase=DialecticPhase.RESOLVED)
        session.resolution = _effect_resolution()
        applied = self._effect("applied")
        outcome = AsyncMock()
        calibration = AsyncMock(return_value=True)
        emit = AsyncMock()
        with patch(
            "src.mcp_handlers.identity.operator.is_operator_caller",
            return_value=True,
        ), _patch_dialectic("pg_get_resolution_effect",
            new=AsyncMock(side_effect=[self._effect("pending"), applied]),
        ), _patch_dialectic("load_session", new=AsyncMock(return_value=session)
        ), _patch_dialectic("_apply_durable_resolution_effect",
            new=AsyncMock(return_value=_ResolutionEffectResult(
                "applied", True, {"success": True}
            )),
        ) as apply_effect, _patch_dialectic("record_resolution_outcome", new=outcome
        ), _patch_dialectic("update_calibration_from_dialectic", new=calibration
        ), _patch_dialectic("_emit_dialectic_event", new=emit):
            data = parse_result(await handle_reconcile_resolution_effect({
                "session_id": "s1",
                "effect_disposition": "apply_pending",
            }))
        assert data["success"] is True
        assert data["telemetry_owner"] is True
        assert data["telemetry_attempted"] is True
        assert "does not attest" in data["telemetry_note"]
        apply_effect.assert_awaited_once_with(session, session.resolution)
        outcome.assert_not_awaited()
        calibration.assert_awaited_once_with(session, session.resolution)
        emit.assert_awaited_once_with(
            "dialectic_resolved",
            session,
            action=session.resolution.action,
            manually_reconciled=False,
        )

    @pytest.mark.asyncio
    async def test_apply_pending_race_loser_does_not_repeat_telemetry(self):
        from src.mcp_handlers.dialectic.handlers import (
            _ResolutionEffectResult,
            handle_reconcile_resolution_effect,
        )

        session = _make_session(phase=DialecticPhase.RESOLVED)
        session.resolution = _effect_resolution()
        telemetry = AsyncMock()
        with patch(
            "src.mcp_handlers.identity.operator.is_operator_caller",
            return_value=True,
        ), _patch_dialectic("pg_get_resolution_effect",
            new=AsyncMock(side_effect=[
                self._effect("pending"), self._effect("applied")
            ]),
        ), _patch_dialectic("load_session", new=AsyncMock(return_value=session)
        ), _patch_dialectic("_apply_durable_resolution_effect",
            new=AsyncMock(return_value=_ResolutionEffectResult(
                "applied", False, {"success": True}
            )),
        ), _patch_dialectic("_record_operator_resolution_telemetry",
            new=telemetry,
        ):
            data = parse_result(await handle_reconcile_resolution_effect({
                "session_id": "s1",
                "effect_disposition": "apply_pending",
            }))

        assert data["success"] is True
        assert data["telemetry_owner"] is False
        assert data["telemetry_attempted"] is False
        telemetry.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_apply_pending_superseded_skips_resume_calibration(self):
        from src.mcp_handlers.dialectic.handlers import (
            _ResolutionEffectResult,
            handle_reconcile_resolution_effect,
        )

        session = _make_session(phase=DialecticPhase.RESOLVED)
        session.resolution = _effect_resolution()
        execution = {
            "success": True,
            "no_op": True,
            "superseded": True,
            "reason": "pause_generation_superseded",
        }
        calibration = AsyncMock(return_value=True)
        emit = AsyncMock()
        with patch(
            "src.mcp_handlers.identity.operator.is_operator_caller",
            return_value=True,
        ), _patch_dialectic("pg_get_resolution_effect",
            new=AsyncMock(side_effect=[
                self._effect("pending"), self._effect("applied")
            ]),
        ), _patch_dialectic("load_session", new=AsyncMock(return_value=session)
        ), _patch_dialectic("_apply_durable_resolution_effect",
            new=AsyncMock(return_value=_ResolutionEffectResult(
                "applied", True, execution
            )),
        ), _patch_dialectic("update_calibration_from_dialectic", new=calibration
        ), _patch_dialectic("_emit_dialectic_event", new=emit):
            data = parse_result(await handle_reconcile_resolution_effect({
                "session_id": "s1",
                "effect_disposition": "apply_pending",
            }))

        assert data["success"] is True
        assert data["telemetry_attempted"] is True
        assert data["execution"] == execution
        calibration.assert_not_awaited()
        emit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_mark_uncertain_fences_exact_owner(self):
        from src.mcp_handlers.dialectic.handlers import (
            handle_reconcile_resolution_effect,
        )

        quarantine = AsyncMock(return_value=True)
        with patch(
            "src.mcp_handlers.identity.operator.is_operator_caller",
            return_value=True,
        ), _patch_dialectic("pg_get_resolution_effect",
            new=AsyncMock(side_effect=[
                self._effect("applying"),
                self._effect("unknown_partial"),
            ]),
        ), _patch_dialectic("pg_quarantine_resolution_effect", new=quarantine
        ):
            data = parse_result(await handle_reconcile_resolution_effect({
                "session_id": "s1",
                "effect_disposition": "mark_uncertain",
                "effect_owner_token": "owner-1",
                "reason": "request was cancelled",
            }))
        assert data["success"] is True
        quarantine.assert_awaited_once_with(
            "s1", "owner-1", "operator quarantined abandoned claim: request was cancelled"
        )

    @pytest.mark.asyncio
    async def test_mark_applied_only_closes_unknown_partial_and_emits_once(self):
        from src.mcp_handlers.dialectic.handlers import (
            handle_reconcile_resolution_effect,
        )

        session = _make_session(phase=DialecticPhase.RESOLVED)
        session.resolution = _effect_resolution()
        ack = AsyncMock(return_value=True)
        outcome = AsyncMock()
        calibration = AsyncMock(return_value=True)
        emit = AsyncMock()
        with patch(
            "src.mcp_handlers.identity.operator.is_operator_caller",
            return_value=True,
        ), _patch_dialectic("pg_get_resolution_effect",
            new=AsyncMock(side_effect=[
                self._effect("unknown_partial"),
                self._effect("applied"),
            ]),
        ), _patch_dialectic("pg_acknowledge_resolution_effect", new=ack), _patch_dialectic("load_session", new=AsyncMock(return_value=session)
        ), _patch_dialectic("record_resolution_outcome", new=outcome), _patch_dialectic("update_calibration_from_dialectic", new=calibration
        ), _patch_dialectic("_emit_dialectic_event", new=emit
        ):
            data = parse_result(await handle_reconcile_resolution_effect({
                "session_id": "s1",
                "effect_disposition": "mark_applied",
                "effect_updated_at": self.UPDATED_AT.isoformat(),
                "reason": "live state repaired",
            }))
        assert data["success"] is True
        assert data["telemetry_attempted"] is True
        assert "does not attest" in data["telemetry_note"]
        ack.assert_awaited_once_with(
            "s1",
            "live state repaired",
            expected_updated_at=self.UPDATED_AT,
        )
        outcome.assert_awaited_once()
        calibration.assert_awaited_once_with(session, session.resolution)
        emit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_mark_applied_preserves_legacy_noop_and_skips_calibration(self):
        from src.mcp_handlers.dialectic.handlers import (
            handle_reconcile_resolution_effect,
        )

        session = _make_session(phase=DialecticPhase.RESOLVED)
        session.resolution = _effect_resolution()
        prior_execution = {
            "success": True,
            "no_op": True,
            "reason": "legacy_unbound_session",
        }
        unknown = self._effect(
            "unknown_partial", execution_result_json=prior_execution
        )
        reconciled_execution = {
            **prior_execution,
            "manually_reconciled": True,
            "reconciliation_reason": "operator verified live state",
            "operator_reconciliation": {
                "success": True,
                "reason": "operator verified live state",
            },
        }
        applied = self._effect(
            "applied", execution_result_json=reconciled_execution
        )
        outcome = AsyncMock()
        calibration = AsyncMock(return_value=True)
        emit = AsyncMock()
        with patch(
            "src.mcp_handlers.identity.operator.is_operator_caller",
            return_value=True,
        ), _patch_dialectic("pg_get_resolution_effect",
            new=AsyncMock(side_effect=[unknown, applied]),
        ), _patch_dialectic("pg_acknowledge_resolution_effect",
            new=AsyncMock(return_value=True),
        ), _patch_dialectic("load_session", new=AsyncMock(return_value=session)
        ), _patch_dialectic("record_resolution_outcome", new=outcome
        ), _patch_dialectic("update_calibration_from_dialectic", new=calibration
        ), _patch_dialectic("_emit_dialectic_event", new=emit):
            data = parse_result(await handle_reconcile_resolution_effect({
                "session_id": "s1",
                "effect_disposition": "mark_applied",
                "effect_updated_at": self.UPDATED_AT.isoformat(),
                "reason": "operator verified live state",
            }))

        assert data["success"] is True
        outcome.assert_awaited_once()
        execution = outcome.await_args.args[2]
        assert execution["reason"] == "legacy_unbound_session"
        assert execution["manually_reconciled"] is True
        assert (
            execution["reconciliation_reason"]
            == "operator verified live state"
        )
        calibration.assert_not_awaited()
        emit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_mark_applied_refuses_applying_state_seen_by_operator(self):
        from src.mcp_handlers.dialectic.handlers import (
            handle_reconcile_resolution_effect,
        )

        acknowledge = AsyncMock(return_value=True)
        with patch(
            "src.mcp_handlers.identity.operator.is_operator_caller",
            return_value=True,
        ), _patch_dialectic("pg_get_resolution_effect",
            new=AsyncMock(return_value=self._effect("applying")),
        ), _patch_dialectic("pg_acknowledge_resolution_effect",
            new=acknowledge,
        ):
            data = parse_result(await handle_reconcile_resolution_effect({
                "session_id": "s1",
                "effect_disposition": "mark_applied",
                "reason": "live state repaired",
            }))

        assert data["success"] is False
        assert data["error_code"] == "RESOLUTION_EFFECT_ACK_REFUSED"
        acknowledge.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_mark_applied_requires_inspected_record_version(self):
        from src.mcp_handlers.dialectic.handlers import (
            handle_reconcile_resolution_effect,
        )

        acknowledge = AsyncMock(return_value=True)
        with patch(
            "src.mcp_handlers.identity.operator.is_operator_caller",
            return_value=True,
        ), _patch_dialectic("pg_get_resolution_effect",
            new=AsyncMock(return_value=self._effect("unknown_partial")),
        ), _patch_dialectic("pg_acknowledge_resolution_effect",
            new=acknowledge,
        ):
            data = parse_result(await handle_reconcile_resolution_effect({
                "session_id": "s1",
                "effect_disposition": "mark_applied",
                "reason": "live state repaired",
            }))

        assert data["success"] is False
        assert data["error_code"] == "MISSING_PARAM"
        assert "effect_updated_at" in data["error"]
        acknowledge.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_mark_applied_rejects_invalid_inspected_record_version(self):
        from src.mcp_handlers.dialectic.handlers import (
            handle_reconcile_resolution_effect,
        )

        acknowledge = AsyncMock(return_value=True)
        with patch(
            "src.mcp_handlers.identity.operator.is_operator_caller",
            return_value=True,
        ), _patch_dialectic("pg_get_resolution_effect",
            new=AsyncMock(return_value=self._effect("unknown_partial")),
        ), _patch_dialectic("pg_acknowledge_resolution_effect",
            new=acknowledge,
        ):
            data = parse_result(await handle_reconcile_resolution_effect({
                "session_id": "s1",
                "effect_disposition": "mark_applied",
                "effect_updated_at": "2026-10-16T00:00:00",
                "reason": "live state repaired",
            }))

        assert data["success"] is False
        assert data["error_code"] == "INVALID_EFFECT_UPDATED_AT"
        assert "timezone offset" in data["error"]
        acknowledge.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_mark_applied_refuses_version_before_unknown_transition(self):
        from src.mcp_handlers.dialectic.handlers import (
            handle_reconcile_resolution_effect,
        )

        inspected_at = datetime(2026, 10, 16, tzinfo=timezone.utc)
        current_at = inspected_at + timedelta(seconds=1)
        acknowledge = AsyncMock(return_value=False)
        get_effect = AsyncMock(side_effect=[
            self._effect("unknown_partial", updated_at=current_at),
            self._effect("unknown_partial", updated_at=current_at),
        ])
        with patch(
            "src.mcp_handlers.identity.operator.is_operator_caller",
            return_value=True,
        ), _patch_dialectic("pg_get_resolution_effect",
            new=get_effect,
        ), _patch_dialectic("pg_acknowledge_resolution_effect",
            new=acknowledge,
        ):
            data = parse_result(await handle_reconcile_resolution_effect({
                "session_id": "s1",
                "effect_disposition": "mark_applied",
                # Copied while the row was still applying. The handler's fresh
                # read sees unknown_partial, but the database CAS must bind the
                # acknowledgement to this older operator-inspected version.
                "effect_updated_at": inspected_at.isoformat(),
                "reason": "live state repaired",
            }))

        assert data["success"] is False
        assert data["error_code"] == "RESOLUTION_EFFECT_ACK_REFUSED"
        acknowledge.assert_awaited_once_with(
            "s1",
            "live state repaired",
            expected_updated_at=inspected_at,
        )
        assert data["resolution_effect"]["updated_at"].endswith("+00:00")

    @pytest.mark.asyncio
    async def test_mark_applied_telemetry_failure_does_not_skip_other_signals(self):
        from src.mcp_handlers.dialectic.handlers import (
            handle_reconcile_resolution_effect,
        )

        session = _make_session(phase=DialecticPhase.RESOLVED)
        session.resolution = _effect_resolution()
        calibration = AsyncMock(return_value=True)
        emit = AsyncMock()
        with patch(
            "src.mcp_handlers.identity.operator.is_operator_caller",
            return_value=True,
        ), _patch_dialectic("pg_get_resolution_effect",
            new=AsyncMock(side_effect=[
                self._effect("unknown_partial"), self._effect("applied")
            ]),
        ), _patch_dialectic("pg_acknowledge_resolution_effect",
            new=AsyncMock(return_value=True),
        ), _patch_dialectic("load_session", new=AsyncMock(return_value=session)
        ), _patch_dialectic("record_resolution_outcome",
            new=AsyncMock(side_effect=RuntimeError("telemetry unavailable")),
        ), _patch_dialectic("update_calibration_from_dialectic", new=calibration
        ), _patch_dialectic("_emit_dialectic_event", new=emit):
            data = parse_result(await handle_reconcile_resolution_effect({
                "session_id": "s1",
                "effect_disposition": "mark_applied",
                "effect_updated_at": self.UPDATED_AT.isoformat(),
                "reason": "live state repaired",
            }))

        assert data["success"] is True
        assert data["telemetry_attempted"] is True
        assert "does not attest" in data["telemetry_note"]
        calibration.assert_awaited_once_with(session, session.resolution)
        emit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_mark_applied_without_terminal_session_reports_telemetry_gap(self):
        from src.mcp_handlers.dialectic.handlers import (
            handle_reconcile_resolution_effect,
        )

        with patch(
            "src.mcp_handlers.identity.operator.is_operator_caller",
            return_value=True,
        ), _patch_dialectic("pg_get_resolution_effect",
            new=AsyncMock(side_effect=[
                self._effect("unknown_partial"), self._effect("applied")
            ]),
        ), _patch_dialectic("pg_acknowledge_resolution_effect",
            new=AsyncMock(return_value=True),
        ), _patch_dialectic("load_session", new=AsyncMock(return_value=None)
        ):
            data = parse_result(await handle_reconcile_resolution_effect({
                "session_id": "s1",
                "effect_disposition": "mark_applied",
                "effect_updated_at": self.UPDATED_AT.isoformat(),
                "reason": "live state repaired",
            }))

        assert data["success"] is True
        assert data["telemetry_attempted"] is False
        assert "terminal session" in data["telemetry_warning"]

    @pytest.mark.asyncio
    async def test_mark_applied_idempotent_replay_emits_no_telemetry(self):
        from src.mcp_handlers.dialectic.handlers import (
            handle_reconcile_resolution_effect,
        )

        telemetry = AsyncMock()
        acknowledge = AsyncMock()
        with patch(
            "src.mcp_handlers.identity.operator.is_operator_caller",
            return_value=True,
        ), _patch_dialectic("pg_get_resolution_effect",
            new=AsyncMock(return_value=self._effect("applied")),
        ), _patch_dialectic("pg_acknowledge_resolution_effect", new=acknowledge
        ), _patch_dialectic("_record_operator_resolution_telemetry",
            new=telemetry,
        ):
            data = parse_result(await handle_reconcile_resolution_effect({
                "session_id": "s1",
                "effect_disposition": "mark_applied",
                "reason": "already repaired",
            }))

        assert data["success"] is True
        assert data["idempotent"] is True
        acknowledge.assert_not_awaited()
        telemetry.assert_not_awaited()
