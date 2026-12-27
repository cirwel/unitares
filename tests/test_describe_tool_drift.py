"""describe_tool returns block must mention every documented response field.

Catches the regression class that triggered spec rev 3 — a documented
contract drifting from actual behavior because nothing tests the description.
"""

import json

import pytest

# Every assertion here is about the tool surface THIS repo ships. On a machine
# with a governance_mcp.plugins package installed, that package's tools land in
# the same decorator registry (see the fixture's docstring in conftest.py), and
# whether a given test saw them came down to collection/import order.
pytestmark = pytest.mark.usefixtures("first_party_tool_surface")


def _assert_eisv_contract(text: str) -> None:
    assert "E=Energy [0,1]" in text
    assert "I=Information Integrity [0,1]" in text
    assert "S=Entropy [0,1]" in text
    assert "V=Valence [-1,1]" in text
    assert "positive=positive smoothed gap" in text
    assert "negative=negative smoothed gap" in text


def test_short_mcp_descriptions_teach_eisv_to_schema_only_clients():
    from src.tool_schemas import get_tool_definitions

    descriptions = {
        tool.name: tool.description for tool in get_tool_definitions(verbosity="short")
    }
    for tool_name in (
        "process_agent_update",
        "get_governance_metrics",
        "simulate_update",
        "outcome_event",
        "observe",
    ):
        _assert_eisv_contract(descriptions[tool_name])


def test_loaded_process_update_description_never_teaches_v_as_void():
    from src.tool_descriptions import TOOL_DESCRIPTIONS

    description = TOOL_DESCRIPTIONS["process_agent_update"]
    _assert_eisv_contract(description)
    assert "Void (V)" not in description
    assert '"V": "Void"' not in description
    assert '"V": "Valence"' in description


def test_every_advertised_tool_resolves_at_dispatch():
    """A tool advertised by MCP schemas must also resolve at dispatch time.

    Generalized from a get_server_info-only assertion (2026-08-29). The
    original pinned one name against the #431/#433 incident; the invariant it
    was really protecting applies to the whole advertised surface, so assert it
    there instead of on one sentinel.
    """
    from src.mcp_handlers import TOOL_HANDLERS, refresh_tool_handlers_from_registry
    from src.mcp_handlers.tool_stability import list_all_aliases
    from src.tool_schemas import get_tool_definitions

    # Mirror the production post-plugin bootstrap step, then inspect the actual
    # mapping the dispatcher reads. Decorator-registry membership alone is not
    # proof that an advertised name can be called.
    refresh_tool_handlers_from_registry()
    aliases = list_all_aliases()
    unresolvable = sorted(
        tool.name
        for tool in get_tool_definitions(verbosity="full")
        if tool.name not in TOOL_HANDLERS and tool.name not in aliases
    )
    assert not unresolvable, (
        "these names are advertised in tool schemas but resolve to nothing at "
        f"dispatch time (agents would hit 'Unknown tool'): {unresolvable}"
    )


@pytest.mark.asyncio
async def test_list_tools_syncs_late_plugin_handler_into_real_dispatch():
    """A plugin registered after the first handler snapshot becomes callable.

    This is the exact embedded/full-suite order that exposed
    ``pi_restart_service``: decorator registration happened after
    ``TOOL_HANDLERS`` initialization. Exercise orientation and then the real
    dispatch mapping, not a union used only by the assertion.
    """
    from mcp.types import TextContent

    from src.mcp_handlers import TOOL_HANDLERS
    from src.mcp_handlers.decorators import _TOOL_DEFINITIONS, mcp_tool
    from src.mcp_handlers.introspection.tool_introspection import handle_list_tools
    from src.services.tool_dispatch_service import run_tool_dispatch_pipeline

    tool_name = "late_plugin_dispatch_probe"
    assert tool_name not in TOOL_HANDLERS
    assert tool_name not in _TOOL_DEFINITIONS

    try:

        @mcp_tool(tool_name, requires_identity="pre_onboard")
        async def late_plugin_handler(arguments):
            return [
                TextContent(
                    type="text",
                    text=json.dumps({"success": True, "echo": arguments.get("probe")}),
                )
            ]

        assert tool_name not in TOOL_HANDLERS
        catalog = json.loads((await handle_list_tools({"lite": False}))[0].text)
        assert tool_name in {tool["name"] for tool in catalog["tools"]}
        assert tool_name in TOOL_HANDLERS

        result = await run_tool_dispatch_pipeline(
            name=tool_name,
            arguments={"probe": "reached-real-dispatch"},
            pre_steps=[],
            post_steps=[],
        )
        assert json.loads(result[0].text) == {
            "success": True,
            "echo": "reached-real-dispatch",
        }
    finally:
        TOOL_HANDLERS.pop(tool_name, None)
        _TOOL_DEFINITIONS.pop(tool_name, None)


@pytest.mark.asyncio
async def test_process_agent_update_describe_mentions_prediction_id():
    from src.mcp_handlers.introspection.tool_introspection import handle_describe_tool

    result = await handle_describe_tool(
        {"tool_name": "process_agent_update", "lite": False}
    )
    body = result[0].text  # MCP TextContent
    assert "prediction_id" in body, (
        "describe_tool returns block must document prediction_id "
        "(spec §6 — exposed in default response modes)"
    )


@pytest.mark.asyncio
async def test_process_agent_update_describe_mentions_warnings():
    from src.mcp_handlers.introspection.tool_introspection import handle_describe_tool

    result = await handle_describe_tool(
        {"tool_name": "process_agent_update", "lite": False}
    )
    body = result[0].text
    assert "warnings" in body, (
        "describe_tool returns block must document warnings "
        "(spec §2 — surfaced via formatters)"
    )


@pytest.mark.asyncio
async def test_process_agent_update_describe_mentions_recent_tool_results():
    from src.mcp_handlers.introspection.tool_introspection import handle_describe_tool

    result = await handle_describe_tool(
        {"tool_name": "process_agent_update", "lite": False}
    )
    body = result[0].text
    assert "recent_tool_results" in body, (
        "describe_tool block must document recent_tool_results "
        "(spec §1 — new agent contract field)"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_name", ["start_session", "onboard"])
async def test_identity_minting_describe_labels_write_and_leads_with_force_new(tool_name):
    from src.mcp_handlers.introspection.tool_introspection import handle_describe_tool

    result = await handle_describe_tool({"tool_name": tool_name, "lite": True})
    data = json.loads(result[0].text)

    assert data["operation"] == "write"
    assert data["parameters"][0].startswith("force_new")
    assert any(p.startswith("parent_agent_id") for p in data["parameters"])
    assert any(p.startswith("spawn_reason") for p in data["parameters"])


@pytest.mark.asyncio
async def test_process_agent_update_lite_mentions_current_parameters():
    import json
    from src.mcp_handlers.introspection.tool_introspection import handle_describe_tool

    result = await handle_describe_tool(
        {"tool_name": "process_agent_update", "lite": True}
    )
    data = json.loads(result[0].text)
    params = "\n".join(data["parameters"])

    for field in (
        "client_session_id",
        "response_text",
        "complexity",
        "confidence",
        "task_type",
        "response_mode",
        "require_strong_identity",
        "recent_tool_results",
    ):
        assert field in params

    assert "parameters:" not in params
    assert "ethical_drift" not in params


@pytest.mark.asyncio
async def test_workflow_alias_describe_resolves_to_canonical_schema():
    import json
    from src.mcp_handlers.introspection.tool_introspection import handle_describe_tool

    result = await handle_describe_tool({"tool_name": "sync_state", "lite": True})
    data = json.loads(result[0].text)
    params = "\n".join(data["parameters"])

    assert data["tool"] == "sync_state"
    assert data["primary_tool"] == "sync_state"
    assert data["implementation_tool"] == "process_agent_update"
    assert data["canonical_tool"] == "process_agent_update"
    assert data["alias"]["reason"] == "intuitive_alias"
    assert data["alias"]["role"] == "primary_agent_workflow"
    assert "response_text" in params
    assert "complexity" in params
    assert "confidence" in params
    assert "sync_state(" in json.dumps(data["common_patterns"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_name",
    ["sync_state", "check_working_state", "record_result"],
)
async def test_workflow_alias_descriptions_carry_eisv_contract(tool_name):
    from src.mcp_handlers.introspection.tool_introspection import handle_describe_tool

    result = await handle_describe_tool({"tool_name": tool_name, "lite": False})
    _assert_eisv_contract(result[0].text)


def test_registered_workflow_alias_notes_omit_private_eisv_vocabulary():
    """Progressive alias notes omit EISV/basin glossary terms on turn 1.

    Full EISV semantics remain available on opt-in introspection via
    describe_tool(..., lite=False) (test_workflow_alias_descriptions_carry_eisv_contract).
    """
    from src.mcp_handlers.tool_stability import EISV_INLINE_SUMMARY, EISV_POINTER, resolve_tool_alias

    for tool_name in ("sync_state", "check_working_state", "record_result"):
        _, alias = resolve_tool_alias(tool_name)
        assert alias is not None
        note = alias.migration_note or ""
        assert EISV_INLINE_SUMMARY not in note
        assert EISV_POINTER not in note
        assert "eisv" not in note.lower()
        assert "basin" not in note.lower()


@pytest.mark.asyncio
async def test_lite_describe_omits_eisv_glossary_while_full_preserves_it():
    """describe_tool(lite=True) stays operational-only; lite=False carries the EISV contract."""
    import json
    from src.mcp_handlers.introspection.tool_introspection import handle_describe_tool

    for tool_name in ("sync_state", "check_working_state", "record_result"):
        lite_res = await handle_describe_tool({"tool_name": tool_name, "lite": True})
        lite_desc = json.loads(lite_res[0].text)["description"]
        assert "eisv" not in lite_desc.lower()
        assert "basin" not in lite_desc.lower()

    full_res = await handle_describe_tool({"tool_name": "check_working_state", "lite": False})
    _assert_eisv_contract(full_res[0].text)


@pytest.mark.asyncio
async def test_list_tools_lite_surfaces_workflow_aliases(monkeypatch):
    """Under GOVERNANCE_TOOL_MODE=lite the compact view names the workflow aliases.

    The compact view follows the deployment's advertised surface, and the
    process default is standard (fourteen tools), so the lite mode is
    pinned here.
    """
    import json
    from src.mcp_handlers.introspection.tool_introspection import handle_list_tools

    monkeypatch.setattr("src.tool_modes.TOOL_MODE", "lite")
    result = await handle_list_tools({"essential_only": True, "lite": True})
    data = json.loads(result[0].text)
    names = [tool["name"] for tool in data["tools"]]

    for alias in (
        "start_session",
        "sync_state",
        "check_working_state",
        "search_shared_memory",
        "record_result",
        "request_review",
    ):
        assert alias in names

    for raw_tool in (
        "onboard",
        "process_agent_update",
        "get_governance_metrics",
        "outcome_event",
    ):
        assert raw_tool not in names

    assert all(set(tool) == {"name"} for tool in data["tools"])


@pytest.mark.asyncio
@pytest.mark.parametrize("lite", [True, False])
async def test_list_tools_filters_by_category(lite, monkeypatch):
    """A category request must not silently return unrelated tools.

    The compact view follows the deployment's advertised surface, and the
    process default (standard) advertises no dialectic tool, so the lite mode
    is pinned: the test is about category filtering, not the default surface.
    """
    import json
    from src.mcp_handlers.introspection.tool_introspection import handle_list_tools

    monkeypatch.setattr("src.tool_modes.TOOL_MODE", "lite")
    result = await handle_list_tools({"category": "  DiAlEcTiC  ", "lite": lite})
    data = json.loads(result[0].text)

    assert data["tools"]
    assert all(tool["name"] != "health_check" for tool in data["tools"])
    if lite:
        from src.mcp_handlers.introspection.tool_catalog import TOOL_RELATIONSHIPS

        assert all(set(tool) == {"name"} for tool in data["tools"])
        assert {
            TOOL_RELATIONSHIPS[tool["name"]]["category"]
            for tool in data["tools"]
        } == {"dialectic"}
    else:
        assert {tool["category"] for tool in data["tools"]} == {"dialectic"}
        assert data["filter_applied"]["category_filter"] == "dialectic"


@pytest.mark.asyncio
async def test_list_tools_treats_whitespace_category_as_all():
    """Whitespace is an omitted category, not a filter that removes everything."""
    import json
    from src.mcp_handlers.introspection.tool_introspection import handle_list_tools

    unfiltered = json.loads((await handle_list_tools({"lite": False}))[0].text)
    whitespace = json.loads(
        (await handle_list_tools({"category": "   ", "lite": False}))[0].text
    )

    assert [tool["name"] for tool in whitespace["tools"]] == [
        tool["name"] for tool in unfiltered["tools"]
    ]
    assert whitespace["filter_applied"]["category_filter"] == "all"


@pytest.mark.asyncio
async def test_outcome_event_lite_mentions_calibration_parameters():
    import json
    from src.mcp_handlers.introspection.tool_introspection import handle_describe_tool

    result = await handle_describe_tool({"tool_name": "outcome_event", "lite": True})
    data = json.loads(result[0].text)
    params = "\n".join(data["parameters"])

    for field in (
        "outcome_type",
        "confidence",
        "prediction_id",
        "decision_action",
        "session_id",
        "verification_source",
    ):
        assert field in params


@pytest.mark.asyncio
async def test_outcome_event_describe_mentions_current_types_and_provenance():
    import json
    from src.mcp_handlers.introspection.tool_introspection import handle_describe_tool

    result = await handle_describe_tool({"tool_name": "outcome_event", "lite": False})
    description = json.loads(result[0].text)["tool"]["description"]

    for text in (
        "trajectory_validated",
        "dialectic_resolved",
        "prediction_id",
        "decision_action",
        "verification_source",
    ):
        assert text in description


@pytest.mark.asyncio
async def test_process_agent_update_describe_mentions_s22_h5_fields():
    from src.mcp_handlers.introspection.tool_introspection import handle_describe_tool

    result = await handle_describe_tool(
        {"tool_name": "process_agent_update", "lite": False}
    )
    body = result[0].text
    for field in ("harness_type", "comparison_key", "task_label", "task_outcome"):
        assert field in body, f"describe_tool must document S22 H5 field {field}"


# Issue #431 — Tool registry drift between describe_tool and the live registry.


@pytest.mark.asyncio
async def test_health_check_describe_mentions_agent_signature():
    """agent_signature appears in every success response (response_base.py:107)
    but was missing from health_check's RETURNS block. Other tools that pass
    through the same wrapper share the same gap; this test guards health_check
    specifically (the case surfaced in #431).

    Inspects the description text inside the response envelope, not the outer
    envelope — the envelope auto-attaches agent_signature via success_response,
    which would mask the docs gap if we asserted on the raw body."""
    import json as _json
    from src.mcp_handlers.introspection.tool_introspection import handle_describe_tool

    result = await handle_describe_tool({"tool_name": "health_check", "lite": False})
    description = _json.loads(result[0].text)["tool"]["description"]
    for field in ("agent_signature", "server_time", "_cache"):
        assert field in description, (
            "describe_tool(health_check) description text must document "
            f"{field} from the shared response wrapper"
        )


def test_the_server_info_the_docs_teach_is_callable():
    """#431: agents read the docs, call the name, and must not hit 'Unknown tool'.

    Until 2026-09-28 the docs taught get_server_info, an alias of
    admin(action='server_info'). The docs now teach the router call, which
    must dispatch. The alias itself stays callable for the Wave 3a BEAM route,
    but no served description teaches it.
    """
    import json
    from pathlib import Path

    from src.mcp_handlers import TOOL_HANDLERS
    from src.mcp_handlers.decorators import _ROUTER_ACTION_HANDLERS
    from src.mcp_handlers.tool_stability import resolve_tool_alias

    assert "admin" in TOOL_HANDLERS
    assert "server_info" in _ROUTER_ACTION_HANDLERS["admin"]
    assert resolve_tool_alias("get_server_info")[0] == "admin"
    descriptions = json.loads(
        (Path(__file__).resolve().parents[1] / "src/tool_descriptions.json").read_text()
    )
    for name in ("health_check", "get_workspace_health"):
        assert "admin(action='server_info', client_session_id=" in descriptions[name]
    for name in ("get_server_info", "get_workspace_health", "admin"):
        assert "health_check(client_session_id=" in descriptions[name]
    naming = [k for k, v in descriptions.items() if "get_server_info" in v]
    assert not naming, f"descriptions still teach get_server_info: {naming}"


def test_no_new_describe_cross_refs_to_unreachable_tools():
    """Names referenced in tool_descriptions.json (SEE ALSO / RELATED TOOLS /
    ALTERNATIVES blocks) must resolve to either a registered tool or a known
    alias. Known consolidated-but-unaliased cases are pinned below and tracked
    against #429 (tool-aliasing cleanup) — any NEW reference will fail this
    test, forcing a decision: register, alias, or remove the reference."""
    import json
    import pathlib
    import re

    from src.mcp_handlers.decorators import list_registered_tools
    from src.mcp_handlers.tool_stability import list_all_aliases

    descriptions = json.loads(pathlib.Path("src/tool_descriptions.json").read_text())
    registered = set(list_registered_tools(include_hidden=True))
    aliased = set(list_all_aliases().keys())

    # Consolidated/internal tools advertised in describe text but not directly
    # callable. Each remains visible because its describe block teaches an
    # umbrella surface (e.g. observe/agent/knowledge) or is an internal helper
    # the operator surface still references. Track via #429 — when an alias is
    # added or the reference is removed, drop from this set.
    known_unreachable_refs = {
        "check_recovery_options",
        "quick_resume",
        "self_recovery_review",
    }

    # Tokens that look like tool names but aren't (markdown words, status
    # values, action names that live behind a consolidated tool). Empty since
    # the 2026-09-28 alias cut: every former entry was a retired alias word,
    # and exempting one would hide a stale reference to it.
    not_tools: set[str] = set()

    referenced = set()
    # Tool references in SEE ALSO / RELATED TOOLS / ALTERNATIVES blocks are
    # formatted as list items: `- tool_name:` or `- tool_name -` or `- tool_name()`.
    # Match only that shape — parameter mentions like `- agent_id (string):` are
    # also list items, so dedupe via the not_tools / param-shape filter below.
    block_re = re.compile(
        r"(?:SEE ALSO|RELATED TOOLS|ALTERNATIVES):\n(.*?)(?:\n\n|\Z)",
        re.S,
    )
    item_re = re.compile(r"^- ([a-z][a-z0-9_]{2,})\b", re.M)
    for tool_name, text in descriptions.items():
        for block in block_re.findall(text):
            for token in item_re.findall(block):
                referenced.add(token)

    plausible_tools = referenced - not_tools
    unresolved = plausible_tools - registered - aliased - known_unreachable_refs

    assert not unresolved, (
        f"describe_tool cross-references {sorted(unresolved)} but those are "
        f"neither registered nor aliased nor pinned in known_unreachable_refs. "
        f"Either register the tool, add an alias in tool_stability.py, remove "
        f"the cross-reference, or add it to known_unreachable_refs with a "
        f"comment tying it to #429."
    )


def _leading_name(param_line: str) -> str:
    import re

    match = re.match(r"^\W*([A-Za-z_][A-Za-z0-9_]*)", param_line)
    return match.group(1) if match else ""


def _schema_property_names(payload) -> set[str]:
    """Every property name under any inputSchema in a describe_tool response."""
    found: set[str] = set()
    if isinstance(payload, dict):
        schema = payload.get("inputSchema")
        if isinstance(schema, dict) and isinstance(schema.get("properties"), dict):
            found |= set(schema["properties"])
        for value in payload.values():
            found |= _schema_property_names(value)
    elif isinstance(payload, list):
        for value in payload:
            found |= _schema_property_names(value)
    return found


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "tool_name",
    ["sync_state", "process_agent_update", "check_working_state", "get_governance_metrics"],
)
async def test_describe_hides_the_identity_params_the_wire_hides(tool_name):
    """The registered schema strips agent_id / agent_name for session-injected
    tools; describe_tool advertised them back until 2026-09-07
    (DESCRIBE_SCHEMA_WIDER_THAN_WIRE)."""
    import json
    from src.mcp_handlers.introspection.tool_introspection import handle_describe_tool

    lite = json.loads((await handle_describe_tool({"tool_name": tool_name, "lite": True}))[0].text)
    assert "response_text" in "\n".join(lite["parameters"]) or tool_name.endswith(("metrics", "state"))
    assert not {_leading_name(p) for p in lite["parameters"]} & {"agent_id", "agent_name"}

    full = json.loads((await handle_describe_tool({"tool_name": tool_name, "lite": False}))[0].text)
    names = _schema_property_names(full)
    assert names, "full describe must carry an inputSchema"
    assert not names & {"agent_id", "agent_name"}


@pytest.mark.asyncio
async def test_alias_block_dates_a_consolidated_name_and_not_a_workflow_name():
    import json
    from src.mcp_handlers.introspection.tool_introspection import handle_describe_tool

    # The consolidated (compatibility) aliases were removed on 2026-09-28
    # except get_server_info, kept for the Wave 3a BEAM route; every other
    # alias left is a workflow name and carries no retirement date.
    from src.mcp_handlers.tool_stability import list_all_aliases

    compat = {n for n, a in list_all_aliases().items() if not a.experience}
    assert compat == {"get_server_info"}
    kept = json.loads((await handle_describe_tool({"tool_name": "get_server_info", "lite": False}))[0].text)
    assert kept["alias"]["role"] == "compatibility_alias"
    assert kept["alias"]["deprecated_since"]
    assert "Process details require diagnostic access" in kept["tool"]["description"]

    workflow = json.loads((await handle_describe_tool({"tool_name": "sync_state", "lite": False}))[0].text)
    assert workflow["alias"]["role"] == "primary_agent_workflow"
    assert workflow["alias"]["deprecated_since"] is None


@pytest.mark.asyncio
async def test_describe_and_list_report_the_declared_stability():
    """The stability tier was recorded and never reported until 2026-09-07."""
    import json
    from src.mcp_handlers.introspection.tool_introspection import handle_describe_tool, handle_list_tools

    lite = json.loads((await handle_describe_tool({"tool_name": "sync_state", "lite": True}))[0].text)
    assert lite["stability"] == "stable"  # process_agent_update's tier
    assert lite["operation"] == "write"
    full = json.loads((await handle_describe_tool({"tool_name": "simulate_update", "lite": False}))[0].text)
    assert full["tool"]["stability"] == "experimental"

    listed = json.loads((await handle_list_tools({"lite": False}))[0].text)
    by_name = {t["name"]: t for t in listed["tools"]}
    assert by_name["knowledge"]["stability"] == "stable"
    assert by_name["admin"]["stability"] == "beta"
    lite_listed = json.loads((await handle_list_tools({"lite": True}))[0].text)
    assert all(set(t) == {"name"} for t in lite_listed["tools"])


# F2 of docs/operations/tool-surface-audit-2026-09-12.md: one description per
# advertised name on every rich discovery surface. tools/list is the reference
# — it is what a schema-driven MCP client reads — and full list_tools plus
# describe_tool must open with the same first line. Lite list_tools is names-only.


def _wire_first_lines() -> dict[str, str]:
    """{name: first line of the complete catalog description}.

    Rich list_tools and describe_tool browse the complete catalog even when the
    initial tools/list advertisement is progressive.
    """
    from src.interface_contract import get_public_tool_definitions
    from src.tool_schemas import first_line

    wire = {
        tool.name: first_line(tool.description)
        for tool in get_public_tool_definitions("full")
    }
    assert wire, "the public catalog is empty; nothing to compare"
    assert all(wire.values()), "an advertised tool has no description"
    return wire


@pytest.mark.asyncio
async def test_list_tools_describes_every_advertised_name_as_the_wire_does():
    """list_tools serves the first line tools/list serves, for every name.

    Until 2026-09-12 ``TOOL_DESCRIPTION_OVERRIDES`` outranked the wire inside
    handle_list_tools, so the rewrites of #2148, #2151 and #2158 reached an MCP
    client's tools/list and never reached orientation: 28 of 50 advertised
    names described themselves differently on the two surfaces, including the
    corrected ones. ``identity`` still read "Check current binding or set your
    display name" while the wire warned that an argument-less call may mint
    and persist a new identity; ``dialectic`` hand-listed its actions from a
    table whose own comment recorded two prior drifts.
    """
    import json
    from src.mcp_handlers.introspection.tool_introspection import handle_list_tools

    wire = _wire_first_lines()
    listed = {
        tool["name"]: tool["description"]
        for tool in json.loads((await handle_list_tools({"lite": False}))[0].text)["tools"]
    }
    assert set(wire) <= set(listed), (
        f"advertised names missing from list_tools: {sorted(set(wire) - set(listed))}"
    )
    drifted = {
        name: {"list_tools": listed[name], "tools/list": wire[name]}
        for name in wire
        if listed[name] != wire[name]
    }
    assert not drifted, (
        f"{len(drifted)} advertised name(s) describe themselves differently on "
        f"list_tools and tools/list:\n{json.dumps(drifted, indent=2)}"
    )


@pytest.mark.asyncio
async def test_workflow_aliases_keep_a_real_description_under_a_partial_catalog(
    monkeypatch,
):
    """An alias the schema catalog cannot build still describes itself.

    ``get_public_tool_definitions`` skips an alias with ``except KeyError``
    when its implementation tool is absent from the catalog, the partial-catalog
    case that module documents as deliberately supported. The alias stays in
    ``registered_tool_names`` regardless, and it is in neither the schema
    catalog nor the decorator registry, so between 2026-09-12 and this test all
    eight rendered as ``Tool: sync_state`` there — where the override table had
    previously supplied a curated line. The fallback reads the same
    ``migration_note`` the wire itself would have used.
    """
    import json

    import src.tool_schemas as tool_schemas
    from src.mcp_handlers.introspection.tool_introspection import handle_list_tools
    from src.mcp_handlers.tool_stability import (
        AGENT_WORKFLOW_ALIASES,
        resolve_tool_alias,
    )

    implementations = {resolve_tool_alias(a)[0] for a in AGENT_WORKFLOW_ALIASES}
    complete = tool_schemas.get_tool_definitions

    def partial_catalog(*args, **kwargs):
        return [t for t in complete(*args, **kwargs) if t.name not in implementations]

    monkeypatch.setattr(tool_schemas, "get_tool_definitions", partial_catalog)

    listed = {
        tool["name"]: tool["description"]
        for tool in json.loads((await handle_list_tools({"lite": False}))[0].text)["tools"]
    }
    placeholders = sorted(
        alias
        for alias in AGENT_WORKFLOW_ALIASES
        if listed.get(alias, "").startswith("Tool: ")
    )
    assert not placeholders, (
        f"these workflow aliases lost their description when the schema catalog "
        f"could not build them: {placeholders}"
    )
    for alias in AGENT_WORKFLOW_ALIASES:
        _, alias_info = resolve_tool_alias(alias)
        assert listed[alias] == alias_info.migration_note.split("\n")[0].strip()


@pytest.mark.asyncio
async def test_describe_tool_opens_with_the_wire_first_line_for_every_advertised_name():
    """describe_tool's compact description, and the first line of its full
    one, are the line tools/list serves.

    The eight workflow aliases went through the override table too: the alias
    branch consulted it before the migration note, so describe_tool(sync_state)
    and tools/list(sync_state) disagreed the same way list_tools did.
    """
    import json
    from src.mcp_handlers.introspection.tool_introspection import handle_describe_tool
    from src.tool_schemas import first_line

    drifted = {}
    for name, line in _wire_first_lines().items():
        lite = json.loads((await handle_describe_tool({"tool_name": name, "lite": True}))[0].text)
        full = json.loads((await handle_describe_tool({"tool_name": name, "lite": False}))[0].text)
        seen = {
            "lite": lite.get("description"),
            "full": first_line(full["tool"]["description"]),
        }
        if any(value != line for value in seen.values()):
            drifted[name] = {**seen, "tools/list": line}
    assert not drifted, (
        f"describe_tool disagrees with tools/list:\n{json.dumps(drifted, indent=2)}"
    )


def test_override_table_carries_no_advertised_name():
    """``TOOL_DESCRIPTION_OVERRIDES`` is for dispatch-only alias names only.

    An advertised name's description has one home — src/tool_descriptions.py
    for a registered tool, ``ToolAlias.migration_note`` for a workflow alias —
    and every discovery surface reads it from the wire definition. An entry
    here for such a name is dead on list_tools and a second, competing text on
    describe_tool, which is exactly the drift the parity tests above closed.
    The table keeps answering describe_tool for the pre-consolidation names
    that resolve but never reach the wire (list_agents, get_server_info, ...).
    """
    from src.mcp_handlers.introspection.tool_catalog import TOOL_DESCRIPTION_OVERRIDES
    from src.mcp_handlers.tool_stability import AGENT_WORKFLOW_ALIASES, list_all_aliases

    wire = _wire_first_lines()
    advertised = sorted(set(TOOL_DESCRIPTION_OVERRIDES) & set(wire))
    assert not advertised, (
        f"TOOL_DESCRIPTION_OVERRIDES carries advertised names {advertised}; an "
        "advertised name is described by src/tool_descriptions.py (tool) or its "
        "ToolAlias.migration_note (workflow alias), and list_tools serves the "
        "wire's first line without consulting this table."
    )
    dispatch_only = set(list_all_aliases()) - set(AGENT_WORKFLOW_ALIASES)
    stray = sorted(set(TOOL_DESCRIPTION_OVERRIDES) - dispatch_only)
    assert not stray, (
        f"TOOL_DESCRIPTION_OVERRIDES carries names that are not dispatch-only "
        f"aliases: {stray}"
    )


@pytest.mark.asyncio
async def test_describe_reports_a_router_action_own_narrower_operation():
    """agent(action='list') reads though the agent router also deletes.

    Until 2026-09-28 only the legacy name list_agents answered "read"; the
    class now comes from tool_meta.ACTION_OPERATIONS for the router call.
    """
    import json
    from src.mcp_handlers.introspection.tool_introspection import handle_describe_tool

    listing = json.loads((await handle_describe_tool({"tool_name": "agent", "action": "list", "lite": True}))[0].text)
    assert listing["operation"] == "read"
    router = json.loads((await handle_describe_tool({"tool_name": "agent", "lite": True}))[0].text)
    assert router["operation"] == "write"
    thesis = json.loads((await handle_describe_tool({"tool_name": "dialectic", "action": "thesis", "lite": True}))[0].text)
    assert thesis["operation"] == "write"  # no declared override: dialectic's class


@pytest.mark.asyncio
async def test_describe_refuses_a_removed_name_and_points_at_the_router_call():
    import json
    from src.mcp_handlers.introspection.tool_introspection import handle_describe_tool

    for name, router, action in [("list_agents", "agent", "list"), ("observe_agent", "observe", "agent"),
                                 ("submit_thesis", "dialectic", "thesis")]:
        refusal = json.loads((await handle_describe_tool({"tool_name": name}))[0].text)
        assert refusal["success"] is False, name
        assert refusal["error_code"] == "TOOL_NOT_FOUND", name
        assert f"describe_tool(tool_name='{router}', action='{action}')" in refusal["recovery"]["action"]


@pytest.mark.asyncio
async def test_describe_tool_handler_default_matches_the_advertised_default():
    """The advertised default is lite=false (DescribeToolParams), and every
    validated route got the full record. The handler's own fallback said
    lite=true ("LITE-FIRST"), so only in-process callers that omitted lite got
    the short form, and list_tools' tip, which named the unqualified call "for
    parameters", described neither consistently."""
    import json

    from src.mcp_handlers.introspection.tool_introspection import handle_describe_tool
    from src.mcp_handlers.schemas.admin import DescribeToolParams

    assert DescribeToolParams.model_validate({"tool_name": "sync_state"}).lite is False
    bare = json.loads((await handle_describe_tool({"tool_name": "sync_state"}))[0].text)
    full = json.loads(
        (await handle_describe_tool({"tool_name": "sync_state", "lite": False}))[0].text
    )
    bare.pop("server_time", None)
    full.pop("server_time", None)
    assert bare == full


@pytest.mark.asyncio
async def test_a_workflow_alias_keeps_its_injected_operation_despite_a_requested_action():
    from src.mcp_handlers.introspection.tool_introspection import handle_describe_tool

    plain = json.loads((await handle_describe_tool({"tool_name": "store_finding", "lite": True}))[0].text)
    conflicting = json.loads(
        (await handle_describe_tool({"tool_name": "store_finding", "action": "get", "lite": True}))[0].text
    )
    data = lambda r: r.get("data", r)  # noqa: E731 - envelope or bare payload
    assert data(conflicting)["operation"] == data(plain)["operation"] != "read"


def test_every_description_key_names_a_registered_tool_or_alias():
    """tool_descriptions.json is looked up by registered tool name. A key for a
    name that is neither registered nor an alias is unreachable text that
    describe_tool cannot serve (the 37 removed legacy aliases left 35 of them)."""
    from src.mcp_handlers.tool_stability import list_all_aliases
    from src.tool_descriptions import TOOL_DESCRIPTIONS
    from src.tool_schemas import get_tool_definitions

    reachable = {t.name for t in get_tool_definitions()} | set(list_all_aliases())
    orphans = sorted(k for k in TOOL_DESCRIPTIONS if k not in reachable)
    assert not orphans, f"unreachable description keys: {orphans}"
