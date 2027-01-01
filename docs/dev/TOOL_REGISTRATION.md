# Tool Registration Guide

Status: specialized developer reference. Use for MCP/tool-surface changes, not runtime architecture semantics.

For live wiring (handlers, consolidated `action` → delegate maps, and schemas),
see [`TOOL_EDGE_INDEX.md`](TOOL_EDGE_INDEX.md). For tool documentation, see
[`TOOL_REFERENCE.md`](TOOL_REFERENCE.md). Both are generated from the live
registries.

## Quick Reference: Adding a New Tool

Before adding a public name, follow the [addition check](../integration/INTENT_MAP_AUDIT.md#addition-check).
In the [By need table](../integration/INTENT_MAP.md#by-need), put the name in
backticks under the preferred call or its alternatives. Use italics for
standalone action names and fields in that table. Explain in the PR
why the existing calls cannot serve that need. The registry test checks coverage.

**Step 1: Define schema, description, and metadata.** `src/tool_schemas.py`
builds schemas dynamically from Pydantic models — never hand-write schema
literals. Add three things:

1. A Pydantic `{ToolName}Params` model in a module scanned by
   `_load_pydantic_schemas()` (`src/tool_schemas.py`; CamelCase → snake_case,
   e.g. `MyNewToolParams` → `my_new_tool`). Consolidated routers also declare
   `ACTION_FIELDS` (and `ACTION_REQUIRED_FIELDS` where needed) on the model.
2. The description in `src/tool_descriptions.py`.
3. One `ToolMeta` record in `TOOL_META` (`src/tool_meta.py`): category, tier,
   operation (`read` / `write` / `admin`), stability, and relationships
   (`depends_on` / `related_to`, naming only advertised tools or
   `router(action=...)` calls). Its order among non-alias records defines
   `WIRE_ORDER` / `TOOL_ORDER`, and derives `TOOL_TIERS`, `TOOL_OPERATIONS`,
   `TOOL_CATEGORIES`, `_TOOL_STABILITY`, and `TOOL_RELATIONSHIPS`. Startup
   refuses a registered core tool with no record or a record with no registered
   tool.

**Step 2: Implement the handler** in the matching `src/mcp_handlers/`
subpackage (`admin/`, `lifecycle/`, `knowledge/`, `observability/`,
`dialectic/`, `identity/`, `introspection/`, `support/`, `cirs/`):

```python
@mcp_tool("my_new_tool", timeout=10.0)
async def handle_my_new_tool(arguments: Dict[str, Any]) -> Sequence[TextContent]:
    return success_response({"result": "..."})
```

**Step 3 (optional): Session injection.** If legacy/external non-UUID clients
need `client_session_id` injected, add the registered tool name (never an
alias) to `TOOLS_NEEDING_SESSION_INJECTION` in `src/tool_registration.py`:

```python
TOOLS_NEEDING_SESSION_INJECTION = call_set(
    "registrar.session_injection",
    tools={..., "my_new_tool"},
)
```

**Step 4: Verify discovery.** Every registered tool and primary workflow alias
remains in the complete catalog and stays dispatchable. Add a name to
`PROGRESSIVE_MODE_TOOLS` (`src/tool_modes.py`) only when its schema must appear
in the compact initial `progressive` listing; otherwise clients reach it via
`list_tools` → `describe_tool` → `use_tool`. Category and tier are browsing
metadata, not authorization gates.

**Step 5: Regenerate generated docs.** Run `make docs` to update
`TOOL_REFERENCE.md` and `TOOL_EDGE_INDEX.md` (the CI `smoke` job fails on
drift).

---

## Architecture Overview

### The Registration Points

| File | Purpose | When to Edit |
|------|---------|--------------|
| Pydantic `*Params` model + `src/tool_descriptions.py` | Wire schema, `ACTION_FIELDS`, and description | Always |
| `src/mcp_handlers/<subpackage>/*.py` | `@mcp_tool` handler implementation | Always |
| `src/tool_meta.py` | `ToolMeta` record (category, tier, operation, stability, relationships, `WIRE_ORDER` → `TOOL_ORDER`) | Always |
| `src/tool_registration.py` | Auto-registration pass + `TOOLS_NEEDING_SESSION_INJECTION` | Rarely (session injection or wire registration) |

### Key Modules

| Module | Purpose |
|--------|---------|
| `src/mcp_handlers/decorators.py` | `@mcp_tool`, `ToolDefinition`, `action_router`, unified `_TOOL_DEFINITIONS` registry |
| `src/mcp_handlers/middleware/` | Three-phase dispatch pipeline (`PRE_DISPATCH_STEPS`, `POST_VALIDATION_STEPS`, `POST_EXECUTION_STEPS`) |
| `src/mcp_handlers/consolidated.py` | Consolidated routers declared via `action_router` |
| `src/mcp_handlers/response_formatter.py` | Response mode filtering (`auto`/`minimal`/`compact`/`standard`/`full`) for `process_agent_update` |
| `src/mcp_handlers/__init__.py` | Dispatch entrypoint; delegates to `run_tool_dispatch_pipeline` in `src/services/tool_dispatch_service.py` |
| `src/tool_mode_listing.py` | Per-listing `progressive`/`full` filtering and generated-annotation stripping |

### Auto-Registration System

`auto_register_all_tools` in `src/tool_registration.py` (called from
`src/mcp_server.py`):

1. Loads tool definitions from `src/tool_schemas.py` with generated `title` and
   `default: null` preserved (`get_tool_definitions(property_titles="keep",
   null_defaults="keep")`).
2. Filters to tools in `_TOOL_DEFINITIONS` (`register=True`).
3. Registers the complete catalog unconditionally — legacy
   `GOVERNANCE_TOOL_MODE` values are ignored. `src/tool_mode_listing.py`
   applies `progressive`/`full` filtering and schema annotation policy on
   `tools/list` without removing any dispatch path.
4. Wraps each tool as a typed FastMCP handler returning one compact JSON text
   block (`_mcp_wire_result`, `structured_output=False`, no `outputSchema`) and
   replaces FastMCP's signature-derived schema verbatim with the catalog schema
   (`_advertise_catalog_schema`), preserving bounds, concrete defaults, and
   `$defs` (pinned per tool and property by `tests/test_mcp_schema_parity.py`).
5. Injects `client_session_id` for tools in `TOOLS_NEEDING_SESSION_INJECTION`.
6. Registers with `mcp.tool()`.

**Enforced invariants:**

- **Both-places rule:** Every core tool needs both a `ToolMeta` record in
  `src/tool_meta.py` (`TOOL_ORDER = list(WIRE_ORDER)` in `src/tool_schemas.py`,
  never hand-edited) and `@mcp_tool(register=True)`.
  `_validate_consolidated_tool_order` fails startup if a registered non-hidden
  core handler lacks a `ToolMeta` record or a record has no registered handler.
  Internal router delegates must use `register=False`. Plugins are exempt and
  register schemas via `register_extra_schemas`.
- **One name, one home:** A name must be *either* a registered dispatch tool
  *or* a `tool_stability.py` alias, never both (`resolve_alias` rewrites before
  `TOOL_HANDLERS` lookup). Enforced by `ALIAS_SHADOWS_REGISTERED_TOOL` and
  `test_no_alias_name_is_also_a_registered_tool`.

### Dispatch Pipeline

The dispatch runner executes three middleware phases from
`src/mcp_handlers/middleware/__init__.py` (normalizing MCP `kwargs` wrappers
first so identity inputs are visible before session/alias logic):

<!-- mirrors: src/mcp_handlers/middleware/__init__.py::PRE_DISPATCH_STEPS,POST_VALIDATION_STEPS,POST_EXECUTION_STEPS -->
```
unwrap_kwargs → strip_untrusted_dispatch_metadata → resolve_identity → enforce_caller_proven_identity → verify_trajectory → resolve_alias → inject_identity → validate_params
    ↓ (handler lookup)
check_rate_limit → track_patterns → handler()
    ↓ (result)
apply_experience_envelope → apply_identity_warnings
```

`PRE_DISPATCH_STEPS` and `POST_VALIDATION_STEPS` have signature
`async (name, arguments, ctx) → (name, arguments, ctx) | list[TextContent]`
(returning a list short-circuits with that error). `POST_EXECUTION_STEPS` run
over the handler result with signature `(name, arguments, ctx, result) → result`.
Shared state flows via `DispatchContext`.

---

## Consolidated Tools

Related capabilities are grouped behind `action_router` tools with an `action`
parameter. Authoritative routing lives in `src/mcp_handlers/consolidated.py`
and [`TOOL_EDGE_INDEX.md`](TOOL_EDGE_INDEX.md):

| Consolidated Tool | Actions | Example |
|-------------------|---------|---------|
| `knowledge` | 14 | `knowledge(action='search')` |
| `dialectic` | 10 | `dialectic(action='list')` |
| `observe` | 9 | `observe(action='anomalies')` |
| `admin` | 9 | `admin(action='server_info')` |
| `agent` | 7 | `agent(action='list')` |
| `calibration` | 4 | `calibration(action='check')` |
| `config` | 2 | `config(action='get')` |
| `export` | 2 | `export(action='history')` |

### Creating a Consolidated Tool

Declare the router in `src/mcp_handlers/consolidated.py`:

```python
from .decorators import action_router

handle_my_group = action_router(
    "my_group",
    actions={"action1": handle_individual_tool_1, "action2": handle_individual_tool_2},
    timeout=30.0,
    description="Unified my_group operations.",  # prose only; router appends action list
    default_action="action1",                    # optional fallback when action omitted
    param_maps={"action2": {"q": "query"}},      # optional per-action param remapping
    pre_onboard_actions={"action1"},             # callable unbound; omit = all gated
    examples=["my_group(action='action1')"],     # optional error-message examples
)
```

Set `pre_onboard_actions` deliberately: 7 of the 8 live routers set it
(`export` does not); omitting it gates every action behind strict identity.

Mark delegate handlers `register=False`:

```python
@mcp_tool("individual_tool_1", timeout=10.0, register=False)
async def handle_individual_tool_1(arguments: Dict[str, Any]) -> Sequence[TextContent]:
    ...
```

Add backward-compat aliases in `src/mcp_handlers/tool_stability.py`:

```python
"individual_tool_1": ToolAlias(
    old_name="individual_tool_1",
    new_name="my_group",
    reason="consolidated",
    deprecated_since=datetime(2026, 9, 7),
    migration_note="Use my_group(action='action1')",
    inject_action="action1",
),
```

### Per-Action Schema Contracts (`ACTION_FIELDS` / `ACTION_REQUIRED_FIELDS`)

Consolidated routers advertise one flat JSON Schema (no `oneOf`), so each
router's Pydantic `*Params` model declares which flat parameters belong to each
action (`src/mcp_handlers/schemas/router_actions.py`):

- **`ACTION_FIELDS: ClassVar[Mapping[str, Tuple[str, ...]]]`** — published
  wire field names (using Pydantic field `alias` when set) per action, ordered
  primary-first for concise views. `COMMON_ROUTER_FIELDS` (`action`, `op`,
  `agent_id`, `client_session_id`, `continuity_token`) apply to every action
  implicitly and are not listed.
- **`ACTION_REQUIRED_FIELDS: ClassVar[Mapping[str, Tuple[str, ...]]]`** —
  parameters required for a specific action when the flat schema cannot mark
  them required globally.

Consumers and guards:

- `describe_tool(tool_name=..., action=...)` calls `narrow_schema_to_action` to
  filter properties, recompute `required`, and pin `action.const`.
- `supplied_fields_unused_by_action` warns when a caller sends non-default
  parameters ignored by the chosen action (skipping empty padding and
  alias-injected defaults).
- `tests/test_router_action_fields.py` enforces exact key parity with the
  router's `actions={}`, verifies every named field exists on the model, and
  fails on any unclassified non-common model field.
- When maintaining alias property overrides in `src/alias_schema.py`, verify
  keep/drop lists against the handler and its helpers rather than assuming an
  older field map is complete.

---

## @mcp_tool Decorator Parameters

| Parameter | Default | Contract |
|-----------|---------|----------|
| `name` | fn without `handle_` | Registered tool name |
| `timeout` | `30.0` | Timeout in seconds (`None`: gateway delegates enforcement) |
| `description` | docstring | Fallback description when not overridden in `tool_descriptions.py` |
| `deprecated` / `superseded_by` | `False` / `None` | Deprecation metadata |
| `hidden` | `False` | Omit from `tools/list` while keeping callable |
| `register` | `True` | `False` excludes from MCP registration and `TOOL_HANDLERS` |
| `requires_identity` | `"required"` | `"required"` (bound identity), `"pre_onboard"` (callable unbound), or `"scoped"` (admin-token auth) |
| `requires_verdict` | `"baseline"` | `"high"` wins outright over `stakes_table.py`; `"baseline"` checks `(tool, action)`, then `(tool, None)`, failing closed to `"high"` |
| `known_actions` | `None` | Lowercase action vocabulary clamping `tool_usage` telemetry (unlisted → `action_unlisted`). Auto-filled by `action_router`; set manually on bounded non-router tools (`self_recovery`). Not an authorization gate. |

Router-only kwargs (`pre_onboard_actions`, `default_action`,
`reads_op_as_action`, `source_module`) are passed exclusively by
`action_router`, not hand-authored `@mcp_tool` handlers.

### When to use `register=False`

Use `register=False` for delegates called only through consolidated routers,
internal utilities, and deprecated handlers replaced by aliases. An alias does
*not* make a `register=False` handler dispatchable — it rewrites the call to
the alias's registered `new_name` and injects `action`. An alias whose
`new_name` is itself `register=False` fails with `tool_not_found_error`.

---

## Plugin tools vs. this repo's tools

`_TOOL_DEFINITIONS` reflects the running process, including entry-point plugins
(`governance_mcp.plugins`). Every `ToolDefinition` records `source_module`:
`@mcp_tool` stores `func.__module__`, while `action_router` stores its
*caller's* module (never `decorators.py`).

`decorators.list_plugin_registered_tools()` returns tools declared outside
`decorators._FIRST_PARTY_ROOTS` (`src`, `governance_core`, `config` — pinned to
`pyproject.toml` by `tests/test_decorators.py`). Two consumers rely on this:

- `tool_schemas._is_core_handler` exempts plugins from the `ToolMeta` /
  `TOOL_ORDER` requirement; plugins supply custom schemas via
  `tool_schemas.register_extra_schemas()`.
- `tests/conftest.py::first_party_tool_surface` strips foreign plugin
  registrations during whole-surface tests (`tests/test_describe_tool_drift.py`,
  `tests/test_lite_wire_surface.py`) so results never depend on installed
  plugins or pytest collection order. Request this fixture in any new
  whole-surface test.

---

## Session Injection

Identity is primarily UUID-based (`agent_uuid` from `onboard`). Add a tool to
`TOOLS_NEEDING_SESSION_INJECTION` (`src/tool_registration.py`) only when
external/non-UUID clients require `client_session_id` injection and cannot pass
`agent_uuid` directly.

## Tool-Name Sets

Never hardcode bare sets of tool names in `src/` — calls arrive under aliases,
registered names, or `(tool, action)` pairs. Declare tool-keyed behavior with
`call_set(...)` from `src/tool_call_sets.py` in resolved terms only (registered
tool names and `(tool, action)` pairs) and test membership with
`.matches(tool_name, arguments)` (deliberately no `in` operator). It shares the
dispatch resolver so aliases match identically before or after `resolve_alias`.

- `tests/test_tool_call_sets.py` fails on any alias, unregistered tool, or
  unrouted action in a declared `call_set`.
- `tests/test_no_bare_tool_name_sets.py` fails on any literal table of 2+ tool
  names in `src/` outside `call_set(...)` or its explicit `EXCEPTIONS` map.

---

## What a Parameter Description Costs

Parameter descriptions are paid on every `tools/list`. `src/schema_brief.py`
(`apply_field_description_mode`, via `tool_schemas.advertised_input_schema`)
trims advertised prose while `describe_tool` serves full Pydantic descriptions:

- **Authored override:** `Field(description=..., json_schema_extra={"brief": "..."})`
  always wins, is exempt from `BRIEF_BUDGET`, and strips the `brief` key on all
  caller surfaces.
- **First-sentence trim:** Descriptions within `BRIEF_BUDGET` (140 chars;
  override via `UNITARES_TOOL_SCHEMA_BRIEF_BUDGET`) stay whole. Longer ones
  trim to the first sentence, skipping abbreviations (`e.g.`, `i.e.`, etc.),
  single-letter initials, and breaks under `MIN_BRIEF` (24 chars).
- **Word-boundary cap:** Over-budget first sentences cut on a word boundary
  with an ellipsis.

| Env var | Values | Default | Effect |
|---|---|---|---|
| `UNITARES_TOOL_SCHEMA_FIELD_DESCRIPTIONS` | `brief` / `full` / `off` | `brief` | Controls advertised catalog and `src/alias_schema.py` prose while canonical `describe_tool` preserves full Pydantic descriptions (`off` replaces legacy `UNITARES_TOOL_SCHEMA_STRIP_FIELD_DESCRIPTIONS=1`) |
| `UNITARES_TOOL_SCHEMA_BRIEF_BUDGET` | integer chars | `140` | Per-field character cap |
| `UNITARES_TOOL_SCHEMA_PROPERTY_TITLES` | `strip` / `keep` | `strip` | Strips Pydantic-generated `title` nodes per listing (`apply_property_title_mode`) |
| `UNITARES_TOOL_SCHEMA_NULL_DEFAULTS` | `keep` / `strip` | `keep` | Keeps `default: null` metadata by default (`apply_null_default_mode`); `strip` saves ~4% bytes |

**Authoring rule:** Put the actionable sentence first and caveats after; add a
`brief` override when the first sentence omits required enum values or object
keys. `tests/test_schema_brief.py` enforces identical parameter names, types,
defaults, and requiredness between `brief` and `full`.

### Generated annotations and validation

The registrar keeps generated `title` and `default: null` annotations at
registration so `src/tool_mode_listing.py::apply_listed_schema_policy` can trim
copied `Tool` objects on each `tools/list` — keeping both switches reversible
without mutating wrapper or handler validation. The walk skips caller data
under `default`, `const`, `enum`, examples, and extensions (so fields/values
named `title` or `default` stay intact). Dropping titles changes schema
fingerprints, not validation; null-union stripping (`--boilerplate`) is
diagnostic-only because it alters validation. Mode parity is pinned by
`tests/test_mcp_schema_parity.py`.

---

## Progressive vs. Full Advertisement

Registration is mode-independent: every `register=True` handler and workflow
alias dispatches on `/mcp/`, REST, and stdio. `src/tool_modes.py` and
`src/tool_mode_listing.py` control `tools/list` advertisement only:

- **`UNITARES_TOOL_ADVERTISEMENT`** (default `progressive`; valid:
  `progressive`, `full`; invalid values fail open to `full`). Legacy
  `GOVERNANCE_TOOL_MODE` is ignored. Per-request overrides use
  `set_request_advertisement_mode` or `/v1/tools?mode=...`.
- **`progressive`:** Advertises `PROGRESSIVE_MODE_TOOLS` (core workflow plus
  `list_tools`, `describe_tool`, `use_tool`). Omitted public tools dispatch via
  `use_tool` with full identity, validation, auth, timeout, routing, and
  telemetry. `progressive_aware_hint` rewrites bare `update_finding(...)` and
  `knowledge(...)` hints to `use_tool(...)`.
- **`full`:** Advertises every non-hidden public tool and
  `AGENT_WORKFLOW_ALIASES`. Legacy profile labels (`minimal`, `standard`,
  `lite`, `operator_readonly`, `operator_recovery`) resolve to `full`;
  `list_tools(lite=true)` stays the name-only handshake.

### Surface Cost Diagnostics

`scripts/diagnostics/tool_surface_cost.py` reports compact UTF-8 JSON bytes for
local `ListToolsResult` (excluding JSON-RPC framing/compression) and 4 B/token
estimates without starting lifespan or DB: default surface is the final MCP
listing (`--surface catalog` inspects source definitions; both match
byte-for-byte via `_advertise_catalog_schema`). Use `--mode progressive`,
`--mode full --params`, `--boilerplate`, and `--check-ladder` (containment and
ordering check; unknown modes error). No byte budget authorizes retiring a
capability.

---

## Hints That Name Unadvertised Tools

`scripts/diagnostics/hint_target_advertisement.py` builds a static candidate
inventory across `src/mcp_handlers/` plus `EXTRA_SCAN_FILES`
(`src/tool_meta.py`, which defines `related_to`/`depends_on` served by
`list_tools`).

- **Seed keys & matching:** `HINT_KEYS` (`hint`, `next_call`, `safe_options`,
  `message`, `related_tools`, etc.) seeds literals, nested containers, local
  bindings, and return builders. `STRUCTURED_NAME_KEYS` (`related_tools`,
  `tools`, `related_to`, `depends_on`, `workflows`, `WORKFLOWS`) admit bare
  tool names in literal lists/dicts (or bindings to them); prose requires an
  adjacent `tool(` call shape (excluding `session(s)`). Dangling names report
  as `names_no_such_tool`. Comments, docstrings, dynamic string construction,
  and arbitrary dataflow are outside scope (disclosed in `--json`).
- **Emitter resolution:** Follows bare, imported, and attribute calls up to
  three hops, conservatively merging same-named helpers, treating middleware as
  always reachable, and retaining unresolved paths.
- **Name + action granularity:** Coverage is tracked per `(tool, action)`. Even
  exact name/action coverage does not guarantee argument or response parity
  (e.g. `check_working_state` hides `agent_id` accepted by
  `get_governance_metrics`).
- **Served payload check:** `tests/test_list_tools_names_the_wire.py` directly
  pins the served `list_tools` payload to the mounted wire surface.

### Reviewed candidates and open work

`KNOWN_DEAD_ENDS` <!-- mirrors: scripts/diagnostics/hint_target_advertisement.py::KNOWN_DEAD_ENDS --> is empty. Any deliberate exception must be keyed by
`(tool, source line, action)` with a rationale; moved or deleted entries report
stale, and an entry for one action never suppresses another on the same line.

`--fail-on-finding` exits 0 and runs as a CI smoke gate. Fix actionable hints
or design a separately reviewed surface change rather than adding blind
exceptions or exposing operator tools to clear a finding.

---

## Verification Commands

```bash
# Regenerate TOOL_REFERENCE.md and TOOL_EDGE_INDEX.md
make docs

# Check registered tools count and inspect one tool
curl -s -X POST "http://localhost:8767/v1/tools/call" \
  -H "Content-Type: application/json" \
  -d '{"name": "list_tools", "arguments": {"lite": false}}' | \
  python3 -c "import json,sys; d=json.load(sys.stdin); print(f'Total tools: {len(d.get(\"result\",{}).get(\"tools\",[]))}')"

grep "AUTO_REGISTER" data/logs/mcp_server_error.log | tail -1

curl -s -X POST "http://localhost:8767/v1/tools/call" \
  -H "Content-Type: application/json" \
  -d '{"name": "describe_tool", "arguments": {"tool_name": "my_new_tool"}}'

# Wire cost and schema-annotation checks
python3 scripts/diagnostics/tool_surface_cost.py --mode progressive
python3 scripts/diagnostics/tool_surface_cost.py --mode full --params
python3 scripts/diagnostics/tool_surface_cost.py --check-ladder
python3 scripts/diagnostics/tool_surface_cost.py --boilerplate
python3 scripts/diagnostics/tool_surface_cost.py --surface catalog --mode full

# Dead-end hint scanner
python3 scripts/diagnostics/hint_target_advertisement.py --classify
python3 scripts/diagnostics/hint_target_advertisement.py --fail-on-finding
```

---

## Summary

| Task | Files to Edit |
|------|---------------|
| Add standalone tool | `*Params` model + `src/tool_descriptions.py` + `ToolMeta` in `src/tool_meta.py` + handler in `src/mcp_handlers/<subpackage>/` + `make docs` |
| Add action to consolidated router | `src/mcp_handlers/consolidated.py` (`actions={}`, check `pre_onboard_actions`) + `ACTION_FIELDS` / `ACTION_REQUIRED_FIELDS` on `*Params` + `register=False` on delegate + `make docs` |
| Add dispatch middleware step | `src/mcp_handlers/middleware/` + wire into `PRE_DISPATCH_STEPS`, `POST_VALIDATION_STEPS`, or `POST_EXECUTION_STEPS` |
| Require legacy session injection | `TOOLS_NEEDING_SESSION_INJECTION` `call_set` in `src/tool_registration.py` |
| Key behavior on tool / action | `call_set(...)` from `src/tool_call_sets.py`, matched via `.matches(name, arguments)` |
| Rename / deprecate tool | `src/mcp_handlers/tool_stability.py` (`ToolAlias`) |
| Categorize / tier / classify tool | `src/tool_meta.py` (`ToolMeta` record) |
| Audit wire cost or hint targets | Run `scripts/diagnostics/tool_surface_cost.py` and `scripts/diagnostics/hint_target_advertisement.py` |

---

**Last Updated:** 2026-12-29
