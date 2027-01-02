"""An action-injecting alias must not advertise other actions' parameters.

`search_shared_memory` injects action="search" but inherited the whole
`knowledge` router schema — 47 parameters, `content` / `summary` /
`discovery_id` / `superseded_by` among them. The name says search; the schema
offered to store and update. Callers read the schema, because that is where the
affordances are.

Measured 2026-08-11 against the live tool list: a local gemma4 asked to update a
discovery picked `search_shared_memory` in 3 of 3 trials. Production agrees —
`knowledge` action=update/store is the largest validation-error bucket on the
server (73 rows since 2026-08-01).

Negative result, recorded so nobody re-runs it expecting otherwise: narrowing
the schema did NOT change that pick (still 3/3), nor did naming `UPDATE` in the
router's first description line, nor renaming the alias to
`search_only_shared_memory`. Removing the workflow aliases altogether did —
0/3 to 3/3. The lure is the alias NAME occupying the router's semantic space,
not the parameter list. This module guards the honesty of the schema; it does
not claim to fix tool selection.

Two failure directions to guard, and they pull against each other:
  - advertising a write parameter on a read alias lures callers (the bug)
  - dropping a parameter the action DOES read breaks callers (the overcorrection)

The second is the dangerous one. FastMCP validates alias arguments before
dispatch and these aliases carry no extra-argument passthrough. Its argument
model silently discards undeclared fields, so a wrongly dropped filter loses
its effect before dispatch.
"""

from __future__ import annotations

import inspect
import json

import pytest

import src.mcp_handlers  # noqa: F401  (populates the tool registry)
from src.tool_registration import (
    ALIAS_SCHEMA_DROP,
    ALIAS_SCHEMA_KEEP,
    _ALIAS_ALWAYS_KEEP,
    build_alias_input_schema,
)
from src.mcp_handlers.tool_stability import _TOOL_ALIASES
from src.tool_schemas import get_tool_definitions


def _schema(tool_name: str) -> dict:
    # Via mcp_compat: the SDK exposes `.inputSchema` on 1.x and `.input_schema`
    # on 2.x, and the two versions do differ between dev and CI here.
    from src.mcp_compat import get_tool_input_schema

    for t in get_tool_definitions():
        if t.name == tool_name:
            return get_tool_input_schema(t, {}) or {}
    raise AssertionError(f"{tool_name} has no tool definition")


@pytest.mark.parametrize("table", [ALIAS_SCHEMA_DROP, ALIAS_SCHEMA_KEEP])
def test_every_narrowed_alias_injects_an_action(table):
    """Narrowing only makes sense when the alias pins the action itself."""
    for alias in table:
        info = _TOOL_ALIASES.get(alias)
        assert info is not None, f"{alias} is not a registered alias"
        assert info.inject_action, (
            f"{alias} does not inject an action, so it cannot know which "
            "parameters are out of scope — narrowing it would be a guess"
        )


def test_keep_lists_name_only_real_router_params():
    """A keep entry the router does not have is silent dead weight.

    Keep-lists are allowed only for names with no existing callers, so an
    unrecognised entry cannot break anyone — it just quietly does nothing while
    reading like intent. `related_to` and `discoveries` were in the first draft
    of store_finding's list and neither exists on `knowledge`.
    """
    for alias, keep in ALIAS_SCHEMA_KEEP.items():
        router = _TOOL_ALIASES[alias].new_name
        props = set((_schema(router).get("properties") or {}))
        unknown = sorted(keep - props - _ALIAS_ALWAYS_KEEP)
        assert not unknown, (
            f"{alias} keeps {unknown}, which {router} does not advertise"
        )


def test_write_aliases_do_not_advertise_read_filters():
    """The new write names must not re-create the crowding they exist to fix.

    `store_finding` / `update_finding` were added because a model matching on
    the domain noun never reached `knowledge` — `search_shared_memory` absorbed
    the intent first. A write alias that also advertised `query`, `limit` and
    `search_mode` would compete for read intents the same way, in reverse.
    """
    for alias in ("store_finding", "update_finding"):
        keep = ALIAS_SCHEMA_KEEP[alias]
        for read_only in ("query", "limit", "search_mode", "offset",
                          "include_archived", "semantic", "min_similarity"):
            assert read_only not in keep, (
                f"{alias} advertises the read filter {read_only!r}"
            )


def test_write_aliases_carry_what_their_action_needs():
    """Guard the overcorrection: a keep-list too tight makes the alias useless."""
    assert "discovery_id" in ALIAS_SCHEMA_KEEP["update_finding"], (
        "update_finding cannot identify what to update"
    )
    assert "status" in ALIAS_SCHEMA_KEEP["update_finding"], (
        "update_finding cannot set the field it exists to set — note the router "
        "reads `status`, not the narrow tool's legacy `new_status`"
    )
    assert {"summary", "details"} <= ALIAS_SCHEMA_KEEP["store_finding"], (
        "store_finding cannot carry the finding itself"
    )
    assert "supersedes" in ALIAS_SCHEMA_KEEP["store_finding"], (
        "store_finding must accept `supersedes` directly so superseding a stale "
        "finding works in one call without falling back to knowledge(action='store')"
    )


def test_request_review_wire_schema_is_only_the_friendly_one_call_contract():
    schema = build_alias_input_schema(
        "request_review",
        _schema("dialectic"),
        inject_action=True,
    )
    properties = set(schema["properties"])

    assert properties == (
        ALIAS_SCHEMA_KEEP["request_review"] | _ALIAS_ALWAYS_KEEP
    )
    assert {
        "action",
        "session_id",
        "status",
        "limit",
        "concerns",
        "reviewer_provenance",
    }.isdisjoint(properties)


@pytest.mark.asyncio
async def test_describe_request_review_uses_friendly_wire_schema_and_authority():
    from src.mcp_handlers.introspection.tool_introspection import handle_describe_tool

    result = await handle_describe_tool({
        "tool_name": "request_review",
        "lite": False,
    })
    payload = json.loads(result[0].text)
    tool = payload["tool"]
    properties = set(tool["inputSchema"]["properties"])

    assert properties == (
        ALIAS_SCHEMA_KEEP["request_review"] | _ALIAS_ALWAYS_KEEP
    )
    # The alias advertises its compact summary on tools/list (migration_note via
    # build_alias_tool_definition) and serves summary + detail on describe_tool
    # (lite=False); both open with the same authority claim.
    from src.interface_contract import build_alias_tool_definition
    from src.mcp_handlers.tool_stability import alias_full_description, resolve_tool_alias

    wire_description = build_alias_tool_definition("request_review").description
    _, alias_info = resolve_tool_alias("request_review")
    assert alias_info is not None
    assert tool["description"].startswith(wire_description)
    assert tool["description"] == alias_full_description(alias_info)
    assert "governed, on-record" in wire_description
    assert "governed, on-record" in tool["description"]
    assert tool["name"] == "request_review"
    assert tool["implementation_name"] == "dialectic"


def test_dropped_params_exist_on_the_router():
    """A stale name in the drop list is dead weight that reads as protection."""
    for alias, dropped in ALIAS_SCHEMA_DROP.items():
        router = _TOOL_ALIASES[alias].new_name
        props = set((_schema(router).get("properties") or {}))
        missing = sorted(dropped - props)
        assert not missing, (
            f"{alias} drops {missing}, which {router} no longer advertises. "
            "Remove them from ALIAS_SCHEMA_DROP rather than leaving a list that "
            "looks like it is guarding something."
        )


def test_dropped_params_are_never_read_by_the_injected_action():
    """The membership rule, enforced against handler source.

    This is the overcorrection guard: if someone adds a parameter here that the
    action's code path actually reads, callers silently lose its effect.
    """
    from src.mcp_handlers.knowledge import handlers as knowledge_handlers

    # Only the knowledge/search path is covered today; extend alongside the map.
    assert set(ALIAS_SCHEMA_DROP) == {"search_shared_memory"}, (
        "ALIAS_SCHEMA_DROP grew — extend this test with the new action's "
        "handler source before trusting the new entry"
    )

    # Follow local helper calls, including parser/mode/filter/serialization
    # helpers. Looking only at the handler wrapper missed real field reads in
    # _parse_knowledge_search_request after the search refactor.
    import ast

    pending = [knowledge_handlers.handle_search_knowledge_graph]
    visited = set()
    reads = set()
    while pending:
        obj = pending.pop()
        if obj in visited:
            continue
        visited.add(obj)
        source = inspect.getsource(obj)
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                # handle_search_knowledge_graph delegates single-finding lookups
                # to handle_get_discovery_details with an explicit allowlisted
                # dict; assert `arguments` is never passed directly so a future
                # refactor cannot silently expose dropped pagination fields.
                if node.func.id == "handle_get_discovery_details":
                    passed_names = {
                        ast.unparse(arg).split(".")[-1]
                        for arg in list(node.args) + [kw.value for kw in node.keywords]
                    }
                    assert "arguments" not in passed_names, (
                        "handle_search_knowledge_graph must not pass raw `arguments` "
                        "to handle_get_discovery_details"
                    )
                    continue
                helper = getattr(knowledge_handlers, node.func.id, None)
                if (inspect.isfunction(helper) or inspect.isclass(helper)) and (
                    helper.__module__ == knowledge_handlers.__name__
                ):
                    pending.append(helper)
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in {"get", "pop", "setdefault"}
                    and ast.unparse(node.func.value).split(".")[-1] == "arguments"
                    and node.args and isinstance(node.args[0], ast.Constant)):
                reads.add(node.args[0].value)
            elif (isinstance(node, ast.Subscript)
                  and ast.unparse(node.value).split(".")[-1] == "arguments"
                  and isinstance(node.slice, ast.Constant)):
                reads.add(node.slice.value)
    assert "_parse_knowledge_search_request" in {obj.__name__ for obj in visited}
    assert {"discovery_type", "severity", "include_provenance"} <= reads
    read_anyway = sorted(ALIAS_SCHEMA_DROP["search_shared_memory"] & reads)
    assert not read_anyway, (
        f"the search path reads {read_anyway}, so dropping them from "
        "search_shared_memory's schema would silently discard real filters"
    )


def test_search_action_discovery_includes_parser_filters_and_provenance():
    from src.mcp_handlers.schemas.knowledge import KnowledgeParams

    assert {"discovery_type", "severity", "include_provenance"} <= set(
        KnowledgeParams.ACTION_FIELDS["search"]
    )


@pytest.mark.asyncio
async def test_final_search_alias_retains_filters_without_other_action_controls(monkeypatch):
    from src import mcp_server
    from src.mcp_compat import get_tool_input_schema

    # Query the final registered Tool schema, not just the source keep/drop map.
    monkeypatch.setattr("src.tool_modes.TOOL_MODE", "standard")
    tools = await mcp_server.mcp.list_tools()
    tool = next(tool for tool in tools if tool.name == "search_shared_memory")
    properties = get_tool_input_schema(tool)["properties"]
    assert {"discovery_type", "severity", "include_provenance", "include_cold",
            "query", "response_mode"} <= properties.keys()
    assert not ALIAS_SCHEMA_DROP["search_shared_memory"] & properties.keys()


def test_search_alias_keeps_every_filter_the_action_uses():
    """Subtracting must not cost the caller a real search capability.

    `include_archived` / `include_cold` are the specific trap: the search path
    reads them, but `search_knowledge_graph`'s own schema never declares them —
    so deriving the alias schema from that narrow tool (the obvious approach)
    would have silently removed working parameters. Subtracting keeps them.
    """
    kept = set((_schema("knowledge").get("properties") or {})) - ALIAS_SCHEMA_DROP[
        "search_shared_memory"
    ]
    for search_param in (
        "query", "tags", "status", "discovery_type", "severity",
        "limit", "search_mode", "include_archived", "include_cold",
        "response_mode", "include_provenance",
    ):
        assert search_param in kept, (
            f"{search_param} is a live search parameter but would no longer be "
            "advertised on search_shared_memory"
        )


def test_search_argument_model_discards_removed_controls_and_keeps_filters():
    from src import mcp_server

    tool = mcp_server.mcp._tool_manager.get_tool("search_shared_memory")
    arguments = tool.fn_metadata.arg_model.model_validate({
        "query": "probe", "topic": "legacy", "dry_run": True,
        "discovery_type": "note", "severity": "low", "include_provenance": True,
    }).model_dump_one_level()
    assert "topic" not in arguments and "dry_run" not in arguments
    assert arguments["query"] == "probe"
    assert arguments["discovery_type"] == "note"
    assert arguments["severity"] == "low"
    assert arguments["include_provenance"] is True


def test_discovery_reads_disclose_the_call_gate():
    """Enumerating hosts must say that calling one needs an identity.

    Both discovery tools serve `pre_onboard`; `call_model` is `required`. An
    unbound caller could therefore list every host and fail on all of them —
    the same discoverable-but-unusable shape `accepts_host_id_from` fixes at
    the host level, one level up. The gate stays (model calls are attributed as
    Energy, which needs an agent); the silence about it does not.
    """
    import asyncio
    import json

    from src.mcp_handlers.decorators import get_call_identity_requirement
    from src.mcp_handlers.support.model_inference import (
        handle_describe_inference_host,
        handle_list_inference_hosts,
    )

    requirement = get_call_identity_requirement("call_model", {})

    listed = json.loads(asyncio.run(handle_list_inference_hosts({}))[0].text)
    described = json.loads(
        asyncio.run(handle_describe_inference_host({"host_id": "ollama:local"}))[0].text
    )

    for payload, label in ((listed, "list"), (described, "describe")):
        gate = payload.get("invocation")
        assert gate, f"{label} response does not disclose the call gate"
        assert gate["tool"] == "call_model"
        # Derived, not restated — relaxing the gate must not strand old text.
        assert gate["requires_identity"] == requirement
        if requirement == "required":
            assert "start_session" in gate.get("note", ""), (
                f"{label} says an identity is needed but not how to get one"
            )
        else:
            assert "note" not in gate, (
                "the gate is no longer 'required' but the response still "
                "carries the bind-first note"
            )


@pytest.mark.parametrize(
    "lure", ["content", "summary", "superseded_by"]
)
def test_write_lures_are_gone(lure):
    """The write-only parameters that misled a model remain dropped.

    `discovery_id` was intentionally re-admitted in interface contract 3.18.0
    as a read-only single-finding details lookup on `search_shared_memory`.
    """
    assert lure in ALIAS_SCHEMA_DROP["search_shared_memory"], (
        f"{lure} is back on the read alias; this is the exact affordance that "
        "made a local model choose search_shared_memory for an update task"
    )
