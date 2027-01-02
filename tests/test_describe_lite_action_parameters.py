"""describe_tool(lite=true) names the parameters an alias's action actually uses.

Observed live on 2026-09-26: describe_tool(tool_name='update_finding',
lite=true) listed content, details, summary, discovery_type and tags. It left
out discovery_id, which the update refuses to run without, and status and
resolution_notes, which are what the tool exists to set. Lite filled five
slots in the router schema's property order, and knowledge declares the store
action's text fields first. Legacy aliases that inherit the whole router
schema fared worse: get_discovery_details' lite view listed response_mode,
query, content, details and summary, and never named discovery_id.

A router's flat wire schema can only require `action`, so "required" here has
two sources: the schema's own `required`, and what the action's handler
refuses to run without. The second is derived from the handler source (every
`require_argument(arguments, "<name>")` its code path reaches), independently
of the ACTION_REQUIRED_FIELDS declaration lite serves, and the declaration is
then held to the handlers in both directions.
"""

from __future__ import annotations

import ast
import asyncio
import importlib
import inspect
import json
import re
import textwrap
from unittest.mock import AsyncMock, patch

import pytest

from src.mcp_handlers.decorators import get_tool_registry
from src.mcp_handlers.introspection.tool_introspection import handle_describe_tool
from src.mcp_handlers.schemas.dialectic import DialecticParams
from src.mcp_handlers.schemas.knowledge import KnowledgeParams
from src.mcp_handlers.schemas.router_actions import declared_action_fields
from src.mcp_handlers.tool_stability import (
    AGENT_WORKFLOW_ALIASES,
    _TOOL_ALIASES,
    resolve_tool_alias,
)
from src.tool_schemas import get_pydantic_schemas


def _describe(**arguments) -> dict:
    return json.loads(asyncio.run(handle_describe_tool(arguments))[0].text)


def _lite(tool_name: str, **extra) -> dict[str, str]:
    """Lite parameter name -> its rendered line."""
    payload = _describe(tool_name=tool_name, lite=True, **extra)
    assert "parameters" in payload, payload
    return {line.split(":")[0].split(" (")[0]: line for line in payload["parameters"]}


def _wire_schema(tool_name: str) -> dict:
    return _describe(tool_name=tool_name, lite=False)["tool"]["inputSchema"]


def _router_actions(router_name: str) -> dict:
    """The router's own action -> handler table, as it dispatches."""
    router = inspect.unwrap(get_tool_registry()[router_name])
    actions = inspect.getclosurevars(router).nonlocals.get("actions")
    assert actions, f"{router_name} exposes no action table"
    return actions


def _action_handler(alias_name: str):
    tool_name, alias = resolve_tool_alias(alias_name)
    if alias is not None and alias.inject_action:
        return _router_actions(tool_name)[alias.inject_action]
    return inspect.unwrap(get_tool_registry()[tool_name])


# A refusal written by hand rather than through require_argument:
# error_response("session_id is required", ...). The dialectic write actions
# all refuse this way.
_HAND_WRITTEN_REQUIREMENT = re.compile(r"^(\w+) is required\b")
_HANDLERS_TREE = "src.mcp_handlers"


def _walk_handler(handler, *, stop_at=()) -> tuple[set[str], set[str]]:
    """(reads, required): what the handler's code path reads and refuses without.

    Follows calls into functions of the handler's own package, resolving each
    name in the module of the function that makes the call. It does not follow
    into `stop_at`: a handler that hands off to ANOTHER action's handler
    (knowledge get -> details when discovery_id is present) is routing, and
    the other handler's requirements are that action's.

    Until 2026-11-26 the walk stopped at the handler's own module. Every
    dialectic handler is a thin wrapper around a function in
    phase_submission, resolution_helpers or llm_assisted, so for that router
    the walk saw one line per action, found nothing, and both guards below
    passed without checking anything: session_id went undeclared as a
    requirement of four actions, and thesis declared a parameter it never
    reads. test_the_walk_reaches_the_dialectic_implementations holds the
    reach.

    reads: `arguments.get("x")`, `arguments.pop("x")`, `arguments["x"]` and
    `require_argument(arguments, "x")`.
    required: `require_argument(arguments, "x")` and a hand-written
    `error_response("x is required ...")`. The second is a static match on the
    message, so a refusal that only some calls reach is found too; those are
    listed with their reasons in _CONDITIONAL_REQUIREMENTS.
    """
    start = inspect.unwrap(handler)
    # The handler's package, but never wider than the handlers tree: a handler
    # that lives outside it (knowledge notices is src.knowledge_notices) would
    # otherwise have `src` as its package and the walk could follow any helper
    # in the codebase. Such a handler is walked within its own module.
    package = start.__module__.rpartition(".")[0]
    if not (package + ".").startswith(_HANDLERS_TREE + "."):
        package = start.__module__
    stop = {inspect.unwrap(fn) for fn in stop_at} - {start}
    pending, seen = [start], set()
    reads: set[str] = set()
    required: set[str] = set()
    while pending:
        fn = pending.pop()
        if fn in seen:
            continue
        seen.add(fn)
        module = importlib.import_module(fn.__module__)
        # Not guarded: a function the walk cannot parse is a hole in the
        # guard, and should fail here rather than be skipped.
        tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                helper = getattr(module, node.func.id, None)
                if inspect.isfunction(helper):
                    helper = inspect.unwrap(helper)
                    home = helper.__module__
                    if (
                        home == package or home.startswith(package + ".")
                    ) and helper not in stop:
                        pending.append(helper)
                if (
                    node.func.id == "require_argument"
                    and len(node.args) >= 2
                    and isinstance(node.args[1], ast.Constant)
                ):
                    reads.add(node.args[1].value)
                    required.add(node.args[1].value)
                if (
                    node.func.id == "error_response"
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                ):
                    named = _HAND_WRITTEN_REQUIREMENT.match(node.args[0].value)
                    if named:
                        required.add(named.group(1))
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"get", "pop", "setdefault"}
                and ast.unparse(node.func.value).split(".")[-1] == "arguments"
                and node.args
                and isinstance(node.args[0], ast.Constant)
            ):
                reads.add(node.args[0].value)
            elif (
                isinstance(node, ast.Subscript)
                and ast.unparse(node.value).split(".")[-1] == "arguments"
                and isinstance(node.slice, ast.Constant)
            ):
                reads.add(node.slice.value)
    return reads, required


def _required_by_source(handler, *, stop_at=()) -> set[str]:
    """Every parameter the handler's code path refuses to run without."""
    return _walk_handler(handler, stop_at=stop_at)[1]


def _read_by_source(handler, *, stop_at=()) -> set[str]:
    """Every argument name the handler's code path reads."""
    return _walk_handler(handler, stop_at=stop_at)[0]


# Refusals the static walk finds that a caller of the action is never, or not
# always, asked to satisfy. (router, action) -> {parameter: why}. Each entry
# must still be found by the walk, so one that outlives its refusal fails
# (test_every_conditional_requirement_is_still_found).
_CONDITIONAL_REQUIREMENTS = {
    ("dialectic", "request"): {
        "root_cause": (
            "refused by the llm-assisted reviewer, which request reaches only "
            "with reviewer_mode='llm' and always hands a root_cause built from "
            "reason or issue_description, falling back to a fixed string"
        ),
        "proposed_conditions": (
            "refused by the llm-assisted reviewer only when "
            "reviewer_mode='llm' and session_type='recovery'"
        ),
    },
    ("dialectic", "reconcile_effect"): {
        "reason": (
            "refused only when effect_disposition is mark_uncertain or "
            "mark_applied, which the reason field's description states"
        ),
    },
}


def _call_time_required(router, action, handler, *, stop_at=()) -> set[str]:
    """What `router(action=...)` refuses to run without, on every call."""
    conditional = _CONDITIONAL_REQUIREMENTS.get((router, action), {})
    return _required_by_source(handler, stop_at=stop_at) - set(conditional)


def test_the_source_derivation_finds_the_known_requirements():
    """Guard the fixture: an empty derivation passes every check below."""
    assert _required_by_source(_action_handler("update_finding")) == {"discovery_id"}
    assert _required_by_source(_action_handler("store_finding")) == {"summary"}


@pytest.mark.parametrize("action", ["thesis", "antithesis", "synthesis", "reassign"])
def test_the_walk_reaches_the_dialectic_implementations(action):
    """The same guard for a router whose handlers delegate to another module.

    Each of these is a one-line wrapper in dialectic/handlers.py. A walk that
    stays in that module reads nothing and requires nothing, which is what it
    did while session_id went undeclared here.
    """
    handlers = _router_actions("dialectic")
    reads, required = _walk_handler(handlers[action], stop_at=handlers.values())
    assert "session_id" in reads, sorted(reads)
    assert "session_id" in required, sorted(required)


def test_every_conditional_requirement_is_still_found():
    for (router, action), names in _CONDITIONAL_REQUIREMENTS.items():
        handlers = _router_actions(router)
        found = _required_by_source(handlers[action], stop_at=handlers.values())
        stale = sorted(set(names) - found)
        assert not stale, (
            f"{router} action={action}: {stale} is listed as a conditional "
            "requirement but no refusal for it is reachable any more"
        )


# ---------------------------------------------------------------------------
# Every advertised alias
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("alias_name", AGENT_WORKFLOW_ALIASES)
def test_lite_view_names_every_call_time_required_parameter(alias_name):
    router, alias = resolve_tool_alias(alias_name)
    router_handlers = (
        _router_actions(router).values() if alias.inject_action else ()
    )
    required = set(_wire_schema(alias_name).get("required") or ())
    required |= _call_time_required(
        router,
        alias.inject_action,
        _action_handler(alias_name),
        stop_at=router_handlers,
    )

    lite = _lite(alias_name)
    missing = sorted(required - set(lite))
    assert not missing, (
        f"{alias_name}'s lite view omits {missing}, which the call cannot run "
        f"without. It shows: {list(lite.values())}"
    )
    for name in required - set(_wire_schema(alias_name).get("required") or ()):
        assert lite[name].endswith("(required at call time)"), lite[name]


@pytest.mark.parametrize("alias_name", AGENT_WORKFLOW_ALIASES)
def test_lite_view_names_only_what_the_alias_wire_carries(alias_name):
    """A lite line for a parameter the wire drops sends a caller into a no-op."""
    properties = set(_wire_schema(alias_name).get("properties") or ())
    extra = sorted(set(_lite(alias_name)) - properties)
    assert not extra, f"{alias_name}'s lite view names {extra}, absent from its wire"


def test_update_finding_lite_view_names_what_the_tool_exists_for():
    lite = _lite("update_finding")
    assert lite["discovery_id"] == "discovery_id (required)"
    # The class is stored and the alias's wire declares it (contract 1.20.0),
    # so closing with a standard is one of the things the tool exists for.
    assert {"status", "resolution_notes", "closure_class", "closure_evidence"} <= set(
        lite
    )


# ---------------------------------------------------------------------------
# Every alias that pins a router action, advertised or not
# ---------------------------------------------------------------------------


def _action_pinning_aliases():
    models = get_pydantic_schemas()
    out = []
    for name, alias in sorted(_TOOL_ALIASES.items()):
        if not alias.inject_action:
            continue
        model = models.get(alias.new_name)
        declared = declared_action_fields(model) if model is not None else None
        if declared and alias.inject_action in declared:
            out.append((name, alias.new_name, alias.inject_action, model))
    return out


PINNED = _action_pinning_aliases()


def test_the_survey_found_the_legacy_aliases():
    names = {name for name, *_ in PINNED}
    # Only the workflow aliases pin router actions since the legacy ones went
    # on 2026-09-28; the survey must still find all four of them.
    assert {"update_finding", "store_finding", "search_shared_memory", "request_review"} <= names


@pytest.mark.parametrize(
    "alias_name,router,action,model", PINNED, ids=[p[0] for p in PINNED]
)
def test_pinned_alias_lite_view_stays_inside_its_action(
    alias_name, router, action, model
):
    """An alias that inherits the whole router schema must not list another
    action's parameters in its short view, and must list its own required ones.

    A keep-listed alias may deliberately carry more than its action: request_review
    takes the thesis fields so one call can reach a verdict. Its keep-list is its
    surface.
    """
    from src.alias_schema import ALIAS_SCHEMA_KEEP

    lite = set(_lite(alias_name))
    wire_required = set(_wire_schema(alias_name).get("required") or ())
    own = set(declared_action_fields(model)[action]) | set(
        ALIAS_SCHEMA_KEEP.get(alias_name, ())
    )
    stray = sorted(lite - own - wire_required)
    assert not stray, f"{alias_name} ({router} action={action}) lists {stray}"

    needed = _call_time_required(
        router,
        action,
        _router_actions(router)[action],
        stop_at=_router_actions(router).values(),
    )
    missing = sorted(needed - lite)
    assert not missing, f"{alias_name} omits call-time required {missing}"


def _router_models():
    """Every router model that declares ACTION_FIELDS, with its tool name."""
    return sorted(
        (name, model)
        for name, model in get_pydantic_schemas().items()
        if declared_action_fields(model)
    )


ROUTERS = _router_models()
_NARROWED = [
    (name, action, model)
    for name, model in ROUTERS
    for action in sorted(declared_action_fields(model))
]


def _selector_default(model):
    """The router's default action, or None where `action` is required."""
    field = model.model_fields["action"]
    return None if field.is_required() else field.default


def test_the_survey_found_the_routers_with_a_default_action():
    """Guard the fixture: the selector check below matters where a default exists."""
    defaults = {name for name, model in ROUTERS if _selector_default(model)}
    assert defaults == {
        "self_recovery", "dialectic", "calibration", "config", "export", "file_claim", "agent_mail",
    }


@pytest.mark.parametrize(
    "router,action,model", _NARROWED, ids=[f"{n}-{a}" for n, a, _ in _NARROWED]
)
def test_narrowed_lite_view_says_to_pass_the_action(router, action, model):
    """describe_tool(tool_name=router, action=X, lite=true) is read by a caller
    who fills in the listed parameters. The action fields never include the
    selector, so on a router whose `action` has a default the view named
    neither it nor the value: self_recovery(action='quick') came back as
    `reason` alone, and self_recovery(reason='...') runs the default 'check'.
    """
    lite = _lite(router, action=action)
    assert "action" in lite, (
        f"{router}(action={action!r}) lite view omits the selector: "
        f"{list(lite.values())}"
    )
    assert list(lite)[0] == "action", list(lite.values())
    default = _selector_default(model)
    if default is not None and default != action:
        assert f"'{action}'" in lite["action"], lite["action"]


def test_router_lite_view_narrowed_to_an_action_leads_with_its_requirements():
    lite = _lite("knowledge", action="update")
    names = list(lite)
    assert names[:2] == ["action", "discovery_id"], names
    assert lite["discovery_id"] == "discovery_id (required at call time)"
    assert {"status", "resolution_notes", "closure_class", "closure_evidence"} <= set(
        lite
    )


# ---------------------------------------------------------------------------
# ACTION_REQUIRED_FIELDS is held to the handlers, both directions
# ---------------------------------------------------------------------------


# self_recovery dispatches by hand rather than through action_router, so it
# has no action table to walk; test_router_action_fields.py holds its
# declaration to its known_actions.
_NO_ACTION_TABLE = {"self_recovery"}
_WALKED = [(name, model) for name, model in ROUTERS if name not in _NO_ACTION_TABLE]


def test_every_router_but_the_listed_ones_has_an_action_table_to_walk():
    """A router added without an action_router table must be listed, not skipped."""
    unwalkable = set()
    for name, _model in ROUTERS:
        try:
            _router_actions(name)
        except AssertionError:
            unwalkable.add(name)
    assert unwalkable == _NO_ACTION_TABLE


@pytest.mark.parametrize("router,model", _WALKED, ids=[n for n, _ in _WALKED])
def test_every_action_declares_the_parameters_its_handler_reads(router, model):
    """Lite now shows only an action's declared fields, so a lagging declaration
    hides a working parameter. knowledge update's summary, discovery_type and
    tags, observe anomalies' and aggregate's agent_ids, and dialectic quick's
    issue_description were read by their handlers and missing from it.

    The walk follows helpers across the handler's own package: a read made
    outside it (observe bridge hands its arguments to src/bridge_events.py)
    is not seen here.
    """
    from src.mcp_handlers.schemas.router_actions import (
        COMMON_ROUTER_FIELDS,
        wire_field_names,
    )

    handlers = _router_actions(router)
    fields = set(wire_field_names(model))
    declared = declared_action_fields(model)
    for action, handler in sorted(handlers.items()):
        reads = _read_by_source(handler, stop_at=handlers.values()) & fields
        undeclared = sorted(reads - set(declared[action]) - COMMON_ROUTER_FIELDS)
        assert not undeclared, (
            f"{router} action={action} reads {undeclared}, which its "
            "ACTION_FIELDS entry does not declare"
        )


@pytest.mark.parametrize("router,model", _WALKED, ids=[n for n, _ in _WALKED])
def test_declaration_names_every_requirement_its_handlers_reach(router, model):
    from src.mcp_handlers.schemas.router_actions import wire_field_names

    handlers = _router_actions(router)
    declared = getattr(model, "ACTION_REQUIRED_FIELDS", {})
    fields = set(wire_field_names(model))
    for action, handler in sorted(handlers.items()):
        # Only the router's own parameters: a refusal naming something else
        # (an internal value, a nested key) is not a wire requirement.
        found = fields & _call_time_required(
            router, action, handler, stop_at=handlers.values()
        )
        missing = sorted(found - set(declared.get(action, ())))
        assert not missing, (
            f"{router} action={action} requires {missing} (a require_argument "
            "or a hand-written 'is required' refusal on its code path) but "
            "ACTION_REQUIRED_FIELDS does not declare it"
        )


_DECLARING = [
    (name, model)
    for name, model in ROUTERS
    if getattr(model, "ACTION_REQUIRED_FIELDS", None)
]


def test_the_survey_found_every_requirement_declaration():
    assert {name for name, _ in _DECLARING} == {"knowledge", "dialectic", "agent", "agent_mail"}


@pytest.mark.parametrize("router,model", _DECLARING, ids=[n for n, _ in _DECLARING])
def test_declared_requirements_are_real_parameters_of_their_action(router, model):
    own = declared_action_fields(model)
    for action, names in model.ACTION_REQUIRED_FIELDS.items():
        assert action in own, f"{action} is not a {router} action"
        stray = sorted(set(names) - set(own[action]))
        assert not stray, (
            f"{router} action={action} requires {stray}, not among its ACTION_FIELDS"
        )


_DECLARED_ANYWHERE = [
    (router, action, name)
    for router, model in _DECLARING
    for action, names in sorted(model.ACTION_REQUIRED_FIELDS.items())
    for name in names
]


@pytest.mark.parametrize(
    "router,action,name",
    _DECLARED_ANYWHERE,
    ids=[f"{r}-{a}-{n}" for r, a, n in _DECLARED_ANYWHERE],
)
def test_narrowed_lite_view_marks_each_declared_requirement(router, action, name):
    lite = _lite(router, action=action)
    assert lite.get(name) == f"{name} (required at call time)", list(lite.values())


_DIALECTIC_QUICK_PROBE = {
    "issue_description": "ship the lite fix",
    "position": "ship it",
    "reasoning": "the focused tests pass",
}


@pytest.mark.parametrize(
    "name", sorted(DialecticParams.ACTION_REQUIRED_FIELDS.get("quick", ()))
)
def test_quick_dialectic_refuses_a_call_without_a_declared_requirement(name):
    """Soundness for dialectic's declaration, checked like knowledge's below.

    handle_quick_dialectic is a read: it triages the arguments it is given and
    touches no session state, so it runs unwrapped and unpatched.
    """
    quick = inspect.unwrap(_router_actions("dialectic")["quick"])

    def run(arguments):
        return json.loads(asyncio.run(quick(arguments))[0].text)

    answered = run(dict(_DIALECTIC_QUICK_PROBE))
    assert answered.get("success") is not False, answered

    refused = run({k: v for k, v in _DIALECTIC_QUICK_PROBE.items() if k != name})
    assert refused.get("success") is False, refused
    assert name in refused.get("error", ""), refused


_DIALECTIC_SESSION_WRITES = sorted(
    action
    for action, names in DialecticParams.ACTION_REQUIRED_FIELDS.items()
    if "session_id" in names
)


def test_the_survey_found_the_dialectic_session_writes():
    assert _DIALECTIC_SESSION_WRITES == [
        "antithesis", "consult", "reassign", "reconcile_effect",
        "record_external_verdict", "synthesis", "thesis",
    ]


@pytest.mark.parametrize("action", _DIALECTIC_SESSION_WRITES)
def test_a_dialectic_session_write_refuses_a_call_without_session_id(action):
    """Soundness for the session_id declarations.

    Each of these checks session_id before it resolves the caller or loads
    anything, so the refusal is reachable unwrapped. reconcile_effect refuses
    a caller with no operator credential first, which is still a refusal
    before any session read.
    """
    handler = inspect.unwrap(_router_actions("dialectic")[action])
    load = AsyncMock(side_effect=AssertionError("loaded a session"))
    with (
        patch("src.mcp_handlers.dialectic.phase_submission.load_session", load),
        patch("src.mcp_handlers.dialectic.resolution_helpers.load_session", load),
        patch("src.mcp_handlers.dialectic.llm_assisted.load_session", load),
    ):
        refused = json.loads(
            asyncio.run(handler({"reasoning": "a probe", "reviewer_provenance": {"backend": "probe"}}))[0].text
        )
    assert refused.get("success") is False, refused
    if action != "reconcile_effect":
        assert "session_id" in refused.get("error", ""), refused


# One plausible value per declared parameter, so each probe removes exactly one.
_PROBE_VALUES = {
    "summary": "a probe summary",
    "discovery_id": "2026-09-26T00:00:00.000000+00:00",
    "supersedes_id": "2026-09-25T00:00:00.000000+00:00",
    "evidence_ids": ["2026-09-24T00:00:00.000000+00:00"],
    "verification_basis": "probe",
    "decision_standard": "probe",
}

_DECLARED = sorted(
    (action, name)
    for action, names in KnowledgeParams.ACTION_REQUIRED_FIELDS.items()
    for name in names
)


@pytest.mark.parametrize(
    "action,name", _DECLARED, ids=[f"{a}-{n}" for a, n in _DECLARED]
)
def test_each_declared_requirement_is_refused_when_missing(action, name):
    """Soundness: the handler refuses the call before it reaches the graph."""
    from src.mcp_handlers.consolidated import handle_knowledge

    arguments = {"action": action, "discovery_type": "note"}
    for other in KnowledgeParams.ACTION_REQUIRED_FIELDS[action]:
        if other != name:
            arguments[other] = _PROBE_VALUES[other]

    graph = AsyncMock(side_effect=AssertionError("reached the graph"))
    with (
        patch("src.mcp_handlers.context.get_context_agent_id", return_value=None),
        # A bound caller: the administrative actions refuse an unbound call
        # before they check their parameters.
        patch(
            "src.mcp_handlers.context.get_context_resolved_agent_id",
            return_value="probe-agent",
        ),
        patch("src.mcp_handlers.knowledge.handlers.get_knowledge_graph", graph),
        patch("src.mcp_handlers.knowledge.mutation_helpers.get_knowledge_graph", graph),
        patch(
            "src.mcp_handlers.knowledge.handlers.require_registered_agent",
            return_value=("probe-agent", None),
        ),
        patch(
            "src.mcp_handlers.knowledge.mutation_helpers.require_registered_agent",
            return_value=("probe-agent", None),
        ),
        patch("src.mcp_handlers.utils.check_agent_can_operate", return_value=None),
        patch(
            "src.mcp_handlers.support.agent_auth.verify_agent_ownership",
            return_value=True,
        ),
    ):
        result = asyncio.run(handle_knowledge(arguments))

    payload = json.loads(result[0].text)
    assert payload.get("success") is False, payload
    assert name in payload.get("error", ""), payload
    graph.assert_not_called()
