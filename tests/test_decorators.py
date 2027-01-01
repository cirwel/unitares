"""
Tests for src/mcp_handlers/decorators.py - MCP tool decorator and registry.

Tests the decorator mechanics, registration, and metadata queries.
"""

import pytest
import asyncio
import sys
from pathlib import Path

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from src.mcp_handlers.decorators import (
    mcp_tool,
    get_tool_registry,
    get_tool_timeout,
    get_tool_description,
    get_tool_metadata,
    get_tool_identity_requirement,
    is_tool_deprecated,
    is_tool_hidden,
    list_registered_tools,
    _TOOL_DEFINITIONS,
)


@pytest.fixture(autouse=True)
def clean_registry():
    """Clean up registry before/after each test to prevent cross-contamination."""
    orig = dict(_TOOL_DEFINITIONS)
    yield
    _TOOL_DEFINITIONS.clear()
    _TOOL_DEFINITIONS.update(orig)


class TestMcpToolDecorator:

    def test_registers_tool(self):
        @mcp_tool("test_tool_alpha")
        async def handle_test_tool_alpha(arguments):
            return []

        assert "test_tool_alpha" in _TOOL_DEFINITIONS

    def test_auto_name_from_function(self):
        @mcp_tool()
        async def handle_my_auto_tool(arguments):
            return []

        assert "my_auto_tool" in _TOOL_DEFINITIONS

    def test_custom_timeout(self):
        @mcp_tool("test_timeout_tool", timeout=120.0)
        async def handle_test_timeout_tool(arguments):
            return []

        assert get_tool_timeout("test_timeout_tool") == 120.0

    def test_default_timeout(self):
        @mcp_tool("test_default_to")
        async def handle_test_default_to(arguments):
            return []

        assert get_tool_timeout("test_default_to") == 30.0

    def test_unknown_tool_default_timeout(self):
        assert get_tool_timeout("nonexistent_tool") == 30.0

    @pytest.mark.asyncio
    async def test_none_timeout_delegates_timeout_enforcement(self):
        @mcp_tool("test_delegated_timeout", timeout=None, register=False)
        async def handle_test_delegated_timeout(arguments):
            await asyncio.sleep(0.01)
            return [arguments]

        assert await handle_test_delegated_timeout({"ok": True}) == [{"ok": True}]

    @pytest.mark.asyncio
    async def test_none_timeout_does_not_relabel_inner_timeout(self):
        @mcp_tool("test_inner_timeout", timeout=None, register=False)
        async def handle_test_inner_timeout(_arguments):
            raise asyncio.TimeoutError("inner timeout")

        with pytest.raises(asyncio.TimeoutError, match="inner timeout"):
            await handle_test_inner_timeout({})

    def test_custom_description(self):
        @mcp_tool("test_desc_tool", description="A custom description")
        async def handle_test_desc_tool(arguments):
            return []

        assert get_tool_description("test_desc_tool") == "A custom description"

    def test_description_from_docstring(self):
        @mcp_tool("test_doc_tool")
        async def handle_test_doc_tool(arguments):
            """First line of docstring"""
            return []

        assert get_tool_description("test_doc_tool") == "First line of docstring"

    def test_register_false_not_in_registry(self):
        @mcp_tool("test_internal", register=False)
        async def handle_test_internal(arguments):
            return []

        assert "test_internal" not in _TOOL_DEFINITIONS

    def test_deprecated_metadata(self):
        @mcp_tool("test_old_tool", deprecated=True, superseded_by="test_new_tool")
        async def handle_test_old_tool(arguments):
            return []

        assert is_tool_deprecated("test_old_tool") is True
        meta = get_tool_metadata("test_old_tool")
        assert meta["superseded_by"] == "test_new_tool"

    def test_hidden_metadata(self):
        @mcp_tool("test_hidden_tool", hidden=True)
        async def handle_test_hidden_tool(arguments):
            return []

        assert is_tool_hidden("test_hidden_tool") is True

    def test_not_deprecated_by_default(self):
        @mcp_tool("test_normal_tool")
        async def handle_test_normal_tool(arguments):
            return []

        assert is_tool_deprecated("test_normal_tool") is False
        assert is_tool_hidden("test_normal_tool") is False

    def test_leave_note_is_not_deprecated(self):
        """leave_note is a first-class tool, not a deprecated one.

        Inverted from test_leave_note_marked_deprecated on 2026-08-29 by
        operator decision. It carried deprecated=True from the #429
        consolidation while simultaneously sitting in LITE_MODE_TOOLS and in
        the CLAUDE.md/AGENTS.md shared contract as a workflow tool agents are
        told to use. The flag suppressed it from list_tools orientation and
        stamped a [DEPRECATED] prefix on a supported entry point.

        Sharing an implementation with knowledge(action='note') is not
        supersession. This test pins the decision so the flag cannot drift back.
        """
        # Import handler to trigger decorator registration in the live registry.
        import src.mcp_handlers.knowledge.handlers  # noqa: F401

        assert is_tool_deprecated("leave_note") is False
        meta = get_tool_metadata("leave_note")
        assert meta["superseded_by"] is None

    def test_deprecated_tool_call_emits_log_line(self, caplog):
        """Every call to a deprecated tool must emit a structured log line
        (`deprecated_tool_called: tool=... superseded_by=...`) so the
        operator can grep `mcp_server.log` to measure usage before removing
        the tool per #429's "remove after N weeks" process. Without this,
        the removal decision is blind."""
        import asyncio
        import logging

        @mcp_tool("test_legacy_tool", deprecated=True, superseded_by="test_new_tool")
        async def handle_test_legacy_tool(arguments):
            return []

        with caplog.at_level(logging.WARNING, logger="src.mcp_handlers.decorators"):
            asyncio.run(handle_test_legacy_tool({}))

        deprecation_lines = [
            r.message for r in caplog.records
            if "deprecated_tool_called" in r.message
        ]
        assert len(deprecation_lines) == 1
        assert "tool=test_legacy_tool" in deprecation_lines[0]
        assert "superseded_by=test_new_tool" in deprecation_lines[0]

    def test_non_deprecated_tool_emits_no_deprecation_log(self, caplog):
        """Non-deprecated tools must NOT emit the deprecation log line —
        otherwise the grep signal is meaningless."""
        import asyncio
        import logging

        @mcp_tool("test_modern_tool")
        async def handle_test_modern_tool(arguments):
            return []

        with caplog.at_level(logging.WARNING, logger="src.mcp_handlers.decorators"):
            asyncio.run(handle_test_modern_tool({}))

        deprecation_lines = [
            r.message for r in caplog.records
            if "deprecated_tool_called" in r.message
        ]
        assert deprecation_lines == []

    def test_describe_tool_surfaces_deprecation(self, monkeypatch):
        """describe_tool must inject deprecation block for deprecated tools (#429 council fix).

        Pre-fix, the deprecation lived only in tool_relationships (consumed by
        list_tools) and on the decorator. describe_tool built responses from
        get_tool_definitions only — agents calling describe_tool on a
        deprecated name got no migration hint.

        This asserts the MECHANISM. DEPRECATION_REGISTRY emptied on 2026-09-28
        when request_dialectic_review went with its alias, so the entry is
        synthetic rather than a tool re-deprecated to keep the test alive.
        """
        from src.mcp_handlers.introspection import tool_catalog
        from src.mcp_handlers.introspection.tool_introspection import (
            _describe_tool_deprecation_block,
        )
        from src.mcp_handlers.decorators import get_tool_registry
        from src.mcp_handlers.tool_stability import list_all_aliases

        monkeypatch.setitem(tool_catalog.DEPRECATION_REGISTRY, "probe_old_name", {
            "deprecated_since": "2026-01-29",
            "superseded_by": "dialectic",
            "migration": "Use dialectic(action='request') instead.",
        })
        block = _describe_tool_deprecation_block("probe_old_name")
        assert block is not None
        assert block["deprecated"] is True
        # Asserted as "names a tool the agent can call", not as a literal: the
        # literal was once `self_recovery_review`, a register=False delegate, so
        # the test pinned a migration hint that returned tool_not_found_error.
        callable_names = set(get_tool_registry()) | set(list_all_aliases())
        assert block["superseded_by"] in callable_names
        assert block["superseded_by"] in block["migration"]
        assert _describe_tool_deprecation_block("dialectic") is None

        # A tool that is NOT deprecated returns None -- leave_note included.
        assert _describe_tool_deprecation_block("leave_note") is None

        # Non-deprecated tool returns None
        assert _describe_tool_deprecation_block("process_agent_update") is None


class TestListRegisteredTools:

    def test_list_includes_registered(self):
        @mcp_tool("test_list_a")
        async def handle_a(arguments):
            return []

        @mcp_tool("test_list_b")
        async def handle_b(arguments):
            return []

        tools = list_registered_tools()
        assert "test_list_a" in tools
        assert "test_list_b" in tools

    def test_list_excludes_hidden(self):
        @mcp_tool("test_visible")
        async def handle_vis(arguments):
            return []

        @mcp_tool("test_hidden_list", hidden=True)
        async def handle_hid(arguments):
            return []

        tools = list_registered_tools(include_hidden=False)
        assert "test_visible" in tools
        assert "test_hidden_list" not in tools

    def test_list_includes_hidden_when_requested(self):
        @mcp_tool("test_hidden_inc", hidden=True)
        async def handle_hid_inc(arguments):
            return []

        tools = list_registered_tools(include_hidden=True)
        assert "test_hidden_inc" in tools

    def test_list_excludes_deprecated_when_requested(self):
        @mcp_tool("test_dep_exc", deprecated=True)
        async def handle_dep(arguments):
            return []

        tools = list_registered_tools(include_deprecated=False)
        assert "test_dep_exc" not in tools

    def test_list_sorted(self):
        @mcp_tool("test_zzz")
        async def handle_z(arguments):
            return []

        @mcp_tool("test_aaa")
        async def handle_a(arguments):
            return []

        tools = list_registered_tools()
        aaa_idx = tools.index("test_aaa")
        zzz_idx = tools.index("test_zzz")
        assert aaa_idx < zzz_idx


def _shipped_package_roots() -> set[str]:
    """Top-level packages named by pyproject's ``packages.find`` include list."""
    import tomllib

    pyproject = tomllib.loads((project_root / "pyproject.toml").read_text())
    include = pyproject["tool"]["setuptools"]["packages"]["find"]["include"]
    return {entry.split(".")[0] for entry in include}


class TestToolProvenance:
    """``source_module`` separates this repo's tools from a plugin's.

    An externally-installed ``governance_mcp.plugins`` package registers into
    the same ``_TOOL_DEFINITIONS`` dict, so "registered" alone cannot answer
    "does this repo ship it". Provenance is what the schema/TOOL_ORDER guard
    and the surface-drift tests filter on.
    """

    @staticmethod
    def _declare_in_module(module_name: str, source: str):
        """Execute ``source`` as if it lived in ``module_name``."""
        import types

        from src.mcp_handlers.decorators import action_router

        module = types.ModuleType(module_name)
        module.__dict__.update(mcp_tool=mcp_tool, action_router=action_router)
        exec(source, module.__dict__)
        return module

    def test_mcp_tool_records_the_defining_module(self):
        @mcp_tool("test_provenance_first_party")
        async def handle_first_party(arguments):
            return []

        source = _TOOL_DEFINITIONS["test_provenance_first_party"].source_module
        assert source == handle_first_party.__module__

    def test_action_router_records_the_declaring_module_not_decorators(self):
        """A router's handler is built inside decorators.py, so attributing it
        by ``handler.__module__`` would call every plugin router first-party."""
        self._declare_in_module(
            "fake_governance_plugin.handlers",
            "async def _ping(arguments):\n"
            "    return []\n"
            "action_router('test_provenance_plugin_router', actions={'ping': _ping})\n",
        )

        definition = _TOOL_DEFINITIONS["test_provenance_plugin_router"]
        assert definition.source_module == "fake_governance_plugin.handlers"
        assert definition.handler.__module__ == "src.mcp_handlers.decorators"

    def test_plugin_registrations_are_listed_and_shipped_ones_are_not(self):
        from src.mcp_handlers.decorators import list_plugin_registered_tools

        self._declare_in_module(
            "fake_governance_plugin.handlers",
            "@mcp_tool('test_provenance_plugin_tool')\n"
            "async def handle_plugin_tool(arguments):\n"
            "    return []\n",
        )

        foreign = list_plugin_registered_tools()
        assert "test_provenance_plugin_tool" in foreign
        # A tool this repo ships, registered by importing src.mcp_handlers.
        assert "list_tools" in _TOOL_DEFINITIONS
        assert "list_tools" not in foreign

    def test_first_party_roots_are_exactly_the_packages_pyproject_ships(self):
        """The predicate's roots and the build config must not drift apart.

        ``_FIRST_PARTY_ROOTS`` mirrors ``[tool.setuptools.packages.find]``
        because the built wheel does not carry pyproject.toml to read. It was
        written (#2055) two weeks after #1745 added ``config`` to the wheel and
        never named it. Equality rather than a subset: an extra root is the
        same defect reversed, holding a package this repo does not ship to its
        contracts.
        """
        from src.mcp_handlers.decorators import _FIRST_PARTY_ROOTS

        shipped = _shipped_package_roots()
        # A root is matched as an exact dotted prefix, so an include pattern
        # whose top-level segment is a glob has no faithful mirror in the tuple.
        assert all(root.isidentifier() for root in shipped), sorted(shipped)
        assert set(_FIRST_PARTY_ROOTS) == shipped

    @pytest.mark.parametrize("root", sorted(_shipped_package_roots()))
    @pytest.mark.parametrize(
        ("module_name", "first_party"),
        [
            ("{root}", True),
            ("{root}.probe_handlers", True),
            ("{root}_adjacent.handlers", False),
        ],
        ids=["package", "submodule", "prefix-sharing-sibling"],
    )
    def test_every_shipped_package_declares_first_party_tools(
        self, root, module_name, first_party
    ):
        """A tool declared in a package pyproject ships is not a plugin tool.

        Parametrized from the build config, not from the tuple, so a root
        dropped from the tuple fails here as well as in the equality check.
        The sibling case pins the dotted-prefix match: ``config_loader`` is
        somebody else's package, and ``config`` is a generic enough name for
        that to happen.
        """
        from src.mcp_handlers.decorators import list_plugin_registered_tools

        self._declare_in_module(
            module_name.format(root=root),
            "@mcp_tool('test_provenance_root_probe')\n"
            "async def handle_root_probe(arguments):\n"
            "    return []\n",
        )

        foreign = list_plugin_registered_tools()
        assert ("test_provenance_root_probe" not in foreign) is first_party


class TestDecoratorExecution:

    @pytest.mark.asyncio
    async def test_wrapped_function_executes(self):
        @mcp_tool("test_exec", timeout=5.0)
        async def handle_test_exec(arguments):
            return [{"result": arguments.get("x", 0) + 1}]

        result = await handle_test_exec({"x": 41})
        assert result == [{"result": 42}]

    @pytest.mark.asyncio
    async def test_timeout_returns_error(self):
        @mcp_tool("test_slow", timeout=0.1)
        async def handle_test_slow(arguments):
            await asyncio.sleep(5)
            return []

        result = await handle_test_slow({})
        # Should return error response, not raise
        assert len(result) == 1
        # error_response returns TextContent with JSON
        text = result[0].text if hasattr(result[0], 'text') else str(result[0])
        assert "timed out" in text.lower()

    @pytest.mark.asyncio
    async def test_timeout_emits_coordination_failure_event(self):
        """Wave 0 step 2A: when @mcp_tool wrapper hits TimeoutError, it MUST
        call emit_coordination_failure_sync with the tool_decorator sub-type
        before returning the error_response. Verifies the wire — emit fires
        with correct event_type, payload, and agent_id extracted from arguments."""
        from unittest.mock import patch

        @mcp_tool("test_emit_on_timeout", timeout=0.05)
        async def handle_test_emit_on_timeout(arguments):
            await asyncio.sleep(5)
            return []

        with patch("src.coordination_failure_emit.emit_coordination_failure_sync") as mock_emit:
            result = await handle_test_emit_on_timeout({"agent_id": "test-uuid-1234"})

        # Wrapper still returns the error response — emit doesn't change behavior
        assert len(result) == 1
        text = result[0].text if hasattr(result[0], 'text') else str(result[0])
        assert "timed out" in text.lower()

        # Emit was called with the correct envelope
        mock_emit.assert_called_once()
        call_kwargs = mock_emit.call_args.kwargs
        assert call_kwargs["service"] == "governance_mcp"
        assert call_kwargs["event_type"] == "coordination_failure.mcp_handler_timeout.tool_decorator"
        assert call_kwargs["payload"]["tool_name"] == "test_emit_on_timeout"
        assert call_kwargs["payload"]["timeout_s"] == 0.05
        assert "elapsed_s" in call_kwargs["payload"]
        assert call_kwargs["agent_id"] == "test-uuid-1234"
        # Wave 0 step 2 dedup contract: every coordination_failure event carries
        # an incident_id UUID for §129 dedup. The decorator emit site was the
 # one gap .
        import uuid as _uuid
        incident_id = call_kwargs["payload"]["incident_id"]
        assert isinstance(incident_id, str)
        _uuid.UUID(incident_id)  # raises if not a valid UUID

    @pytest.mark.asyncio
    async def test_timeout_emit_handles_arguments_without_agent_id(self):
        """When arguments dict has no agent_id and no session context, emit
        passes None — column is nullable."""
        from unittest.mock import patch

        @mcp_tool("test_no_agent_id_on_timeout", timeout=0.05)
        async def handle_test_no_agent_id(arguments):
            await asyncio.sleep(5)
            return []

        with patch("src.coordination_failure_emit.emit_coordination_failure_sync") as mock_emit:
            await handle_test_no_agent_id({})

        mock_emit.assert_called_once()
        assert mock_emit.call_args.kwargs["agent_id"] is None
        assert mock_emit.call_args.kwargs["session_id"] is None

    @pytest.mark.asyncio
    async def test_timeout_emit_falls_back_to_context_agent_id(self):
        """For consolidated tools like observe(action=aggregate) that carry no
        agent_id arg, the decorator MUST fall back to the session contextvar.
        Without this, ~100% of timeouts attribute to NULL agent_id (observed
        empirically across 6 events post-2A merge)."""
        from unittest.mock import patch
        from src.mcp_handlers.context import set_session_context, reset_session_context

        @mcp_tool("test_ctx_fallback", timeout=0.05)
        async def handle_test_ctx_fallback(arguments):
            await asyncio.sleep(5)
            return []

        token = set_session_context(
            session_key="caller-session-key",
            client_session_id="client-1",
            agent_id="caller-uuid-from-ctx",
        )
        try:
            with patch("src.coordination_failure_emit.emit_coordination_failure_sync") as mock_emit:
                await handle_test_ctx_fallback({})  # no agent_id in args
        finally:
            reset_session_context(token)

        mock_emit.assert_called_once()
        assert mock_emit.call_args.kwargs["agent_id"] == "caller-uuid-from-ctx"
        assert mock_emit.call_args.kwargs["session_id"] == "caller-session-key"

    @pytest.mark.asyncio
    async def test_timeout_emit_arguments_agent_id_wins_over_context(self):
        """When arguments dict supplies an explicit agent_id, it takes precedence
        over the contextvar — the explicit target trumps the bound caller."""
        from unittest.mock import patch
        from src.mcp_handlers.context import set_session_context, reset_session_context

        @mcp_tool("test_args_wins", timeout=0.05)
        async def handle_test_args_wins(arguments):
            await asyncio.sleep(5)
            return []

        token = set_session_context(
            session_key="caller-session",
            client_session_id="client-1",
            agent_id="caller-uuid",
        )
        try:
            with patch("src.coordination_failure_emit.emit_coordination_failure_sync") as mock_emit:
                await handle_test_args_wins({"agent_id": "explicit-target-uuid"})
        finally:
            reset_session_context(token)

        mock_emit.assert_called_once()
        assert mock_emit.call_args.kwargs["agent_id"] == "explicit-target-uuid"
        # session_id still comes from context regardless
        assert mock_emit.call_args.kwargs["session_id"] == "caller-session"

    @pytest.mark.asyncio
    async def test_timeout_emit_surfaces_action_in_payload(self):
        """Consolidated tools dispatch via arguments['action']; surfacing it in
        payload lets downstream filters distinguish observe(action=aggregate)
        timeouts from observe(action=agent) timeouts without payload archaeology."""
        from unittest.mock import patch

        @mcp_tool("test_action_payload", timeout=0.05)
        async def handle_test_action_payload(arguments):
            await asyncio.sleep(5)
            return []

        with patch("src.coordination_failure_emit.emit_coordination_failure_sync") as mock_emit:
            await handle_test_action_payload({"action": "aggregate"})

        mock_emit.assert_called_once()
        assert mock_emit.call_args.kwargs["payload"]["action"] == "aggregate"

    @pytest.mark.asyncio
    async def test_timeout_emit_omits_action_key_when_absent(self):
        """Non-consolidated tools (no 'action' arg) don't leak a phantom action
        key — payload stays minimal."""
        from unittest.mock import patch

        @mcp_tool("test_no_action_key", timeout=0.05)
        async def handle_test_no_action_key(arguments):
            await asyncio.sleep(5)
            return []

        with patch("src.coordination_failure_emit.emit_coordination_failure_sync") as mock_emit:
            await handle_test_no_action_key({"some_other_arg": "x"})

        mock_emit.assert_called_once()
        assert "action" not in mock_emit.call_args.kwargs["payload"]


class TestGetToolMetadata:

    def test_unknown_tool_returns_empty(self):
        meta = get_tool_metadata("totally_nonexistent")
        assert meta == {}

    def test_unknown_tool_not_deprecated(self):
        assert is_tool_deprecated("totally_nonexistent") is False

    def test_unknown_tool_not_hidden(self):
        assert is_tool_hidden("totally_nonexistent") is False

    def test_unknown_tool_no_description(self):
        assert get_tool_description("totally_nonexistent") == ""


class TestRequiresIdentity:
    """The requires_identity attribute (#425) declares per-tool identity-bootstrap
    behavior. Default is 'required'; pre_onboard tools may run without a bound
    identity. The attribute is the source of truth that the dispatch middleware
    consumes."""

    def test_default_is_required(self):
        @mcp_tool("test_default_identity_tool")
        async def handle_test_default_identity_tool(arguments):
            return []

        assert _TOOL_DEFINITIONS["test_default_identity_tool"].requires_identity == "required"
        assert get_tool_identity_requirement("test_default_identity_tool") == "required"

    def test_explicit_pre_onboard(self):
        @mcp_tool("test_pre_onboard_tool", requires_identity="pre_onboard")
        async def handle_test_pre_onboard_tool(arguments):
            return []

        assert get_tool_identity_requirement("test_pre_onboard_tool") == "pre_onboard"

    def test_explicit_scoped(self):
        @mcp_tool("test_scoped_tool", requires_identity="scoped")
        async def handle_test_scoped_tool(arguments):
            return []

        assert get_tool_identity_requirement("test_scoped_tool") == "scoped"

    def test_invalid_requires_identity_raises(self):
        with pytest.raises(ValueError, match="requires_identity must be one of"):
            @mcp_tool("test_bad_value", requires_identity="anonymous")
            async def handle_test_bad_value(arguments):
                return []

    def test_unknown_tool_defaults_to_required(self):
        # Fail-closed: tools not in the registry must be treated as
        # identity-required by middleware (otherwise an unregistered handler
        # could surface as pre-onboard exempt).
        assert get_tool_identity_requirement("totally_nonexistent_tool") == "required"

    def test_function_attribute_attached(self):
        @mcp_tool("test_attr_attached", requires_identity="pre_onboard")
        async def handle_test_attr_attached(arguments):
            return []

        assert handle_test_attr_attached._mcp_requires_identity == "pre_onboard"


class TestPreOnboardToolsClassification:
    """Verify the canonical PRE_ONBOARD set is correctly declared on the
    handlers themselves (not just the test). These tools must run pre-onboard
    or the agent cannot inspect the protocol surface to decide what to call."""

    EXPECTED_PRE_ONBOARD = {
        "health_check",
        "list_tools",
        "describe_tool",
        "get_governance_metrics",
        "skills",
        "identity",
        "start_session",
        "bind_session",
    }

    def test_all_canonical_pre_onboard_tools_are_declared(self):
        # Trigger handler registration by importing the modules.
        import src.mcp_handlers  # noqa: F401

        for name in self.EXPECTED_PRE_ONBOARD:
            actual = get_tool_identity_requirement(name)
            assert actual == "pre_onboard", (
                f"Tool {name!r} should be requires_identity='pre_onboard' but is {actual!r}. "
                f"Either fix the handler decorator or update this test if the canonical set changed."
            )

    def test_write_tools_are_required(self):
        import src.mcp_handlers  # noqa: F401

        # Sample of write-bearing tools that must require identity.
        for name in ("process_agent_update", "leave_note", "knowledge"):
            actual = get_tool_identity_requirement(name)
            assert actual == "required", (
                f"Write-bearing tool {name!r} must be requires_identity='required' "
                f"to gate at the middleware boundary; got {actual!r}."
            )


class TestPublicRegistryAccessors:
    """Public registry readers isolate callers from private dicts."""

    def test_is_first_party_module(self):
        from src.mcp_handlers.decorators import is_first_party_module

        assert is_first_party_module("src.mcp_handlers.core") is True
        assert is_first_party_module("governance_core.verification") is True
        assert is_first_party_module("config.governance_config") is True
        assert is_first_party_module("third_party_plugin.tools") is False

    def test_get_registered_tool_definitions_returns_shallow_copy(self):
        from src.mcp_handlers.decorators import get_registered_tool_definitions

        defs = get_registered_tool_definitions()
        assert defs == _TOOL_DEFINITIONS
        assert defs is not _TOOL_DEFINITIONS

    def test_get_router_action_handlers_returns_shallow_copy(self):
        import src.mcp_handlers  # noqa: F401
        from src.mcp_handlers.decorators import (
            _ROUTER_ACTION_HANDLERS,
            get_router_action_handlers,
        )

        handlers = get_router_action_handlers()
        assert handlers == _ROUTER_ACTION_HANDLERS
        assert handlers is not _ROUTER_ACTION_HANDLERS
