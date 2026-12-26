# Tool Registration Guide

Status: specialized developer reference. Use for MCP/tool-surface changes, not runtime architecture semantics.

**For AI agents and developers adding/modifying tools in the governance MCP server.**

For the *current* wiring rather than how to add to it, see
[`TOOL_EDGE_INDEX.md`](TOOL_EDGE_INDEX.md) — generated from the live registries, it resolves
every registered tool to its handler, each consolidated tool's `action` → delegate map, and
the params schema that validates it. For what each tool is for, see
[`TOOL_REFERENCE.md`](TOOL_REFERENCE.md), generated from the same registries.

## Quick Reference: Adding a New Tool

**Step 1: Define the tool's schema and description.** `src/tool_schemas.py` is
dynamically built — there are no hand-written schema literals in it. You add three things:

1. A Pydantic `{ToolName}Params` model in one of the modules scanned by
   `_load_pydantic_schemas()` (`src/tool_schemas.py`) — the tool name is derived
   from the class name by CamelCase → snake_case (`MyNewToolParams` → `my_new_tool`).
2. The tool's description in `src/tool_descriptions.py`.
3. One `ToolMeta` record in `src/tool_meta.py`: category, tier, operation
   (read / write / admin), stability, and relationships. The record's position
   among the registered tools is the `tools/list` order, and the five
   bookkeeping maps (`TOOL_TIERS`, `TOOL_OPERATIONS`, `TOOL_CATEGORIES`,
   `_TOOL_STABILITY`, `TOOL_RELATIONSHIPS`) derive from it; there is nothing
   else to add. Server startup refuses a registered tool with no record and a
   record with no registered tool.

**Step 2: Implement the handler** in the matching subpackage under
`src/mcp_handlers/` (`admin/`, `lifecycle/`, `knowledge/`, `observability/`,
`dialectic/`, `identity/`, `introspection/`, `support/`, `cirs/` — nearly all
handlers live in subpackages now, not top-level `*.py`):
```python
@mcp_tool("my_new_tool", timeout=10.0)
async def handle_my_new_tool(arguments: Dict[str, Any]) -> Sequence[TextContent]:
    # Your implementation
    return success_response({"result": "..."})
```

**Step 3 (optional): Add to session injection list** if it needs `client_session_id` (legacy/external client compatibility — identity is primarily UUID-based via `agent_uuid`):
In `src/tool_registration.py`, add the tool to the `TOOLS_NEEDING_SESSION_INJECTION` call set:
```python
TOOLS_NEEDING_SESSION_INJECTION = call_set(
    "registrar.session_injection",
    tools={..., "my_new_tool"},  # a registered tool name, never an alias
)
```

**Step 4: Verify discovery.** Every registered tool and primary workflow alias
belongs to the complete catalog and stays dispatchable. Add a tool to
`PROGRESSIVE_MODE_TOOLS` only when its schema must appear in the small initial
listing; otherwise clients reach it through `list_tools` → `describe_tool` →
`use_tool`. Keep its schema, ToolMeta record, and handler consistent; the
interface and registry tests catch missing definitions. Category and tier are
browsing metadata, not authorization gates.

**Step 5: Regenerate the generated docs.** Run `make docs`. `TOOL_REFERENCE.md`
and `TOOL_EDGE_INDEX.md` are built from the live registries, and the CI `smoke`
job fails when either no longer matches them, so a new tool, action, alias,
timeout or description ships with its regenerated pages.

---

## Architecture Overview

### The Registration Points

| File | Purpose | When to Edit |
|------|---------|--------------|
| Pydantic `*Params` model + `src/tool_descriptions.py` | Tool schema and description | Always - defines the tool |
| `src/mcp_handlers/<subpackage>/*.py` | Handler implementations with `@mcp_tool` | Always - implements the logic |
| `src/tool_registration.py` | Auto-registration pass + `TOOLS_NEEDING_SESSION_INJECTION` | Rarely - session injection, registration behavior |
| `src/tool_meta.py` | Category, tier, operation, stability and listing order — `TOOL_ORDER` in `src/tool_schemas.py` is `list(WIRE_ORDER)`, derived from the record order, never edited by hand | Always - one `ToolMeta` record per tool |

### Key Modules

| Module | Purpose |
|--------|---------|
| `decorators.py` | `@mcp_tool` decorator, `ToolDefinition` dataclass, `action_router` helper, unified `_TOOL_DEFINITIONS` registry |
| `middleware/` (package, 7 step modules) | Three-phase dispatch pipeline: pre-dispatch → post-validation → post-execution |
| `consolidated.py` | Consolidated tools built declaratively via `action_router` |
| `response_formatter.py` | Response mode filtering (auto/minimal/compact/standard/full) for `process_agent_update` |
| `__init__.py` | Dispatch entrypoint; delegates to `run_tool_dispatch_pipeline` in `src/services/tool_dispatch_service.py` |

### Auto-Registration System

`auto_register_all_tools` in `src/tool_registration.py` (called from `mcp_server.py`):
1. Reads all tool definitions from `tool_schemas.py`
2. **Filters to only tools in `_TOOL_DEFINITIONS`** (tools with `register=True`)
3. **Registers the complete catalog** — legacy `GOVERNANCE_TOOL_MODE` settings
   affect neither registration nor discovery. The listing wrapper applies the
   progressive/full advertisement selection and compacts schema annotations;
   it never removes the underlying dispatch path.
4. Creates FastMCP wrappers for each tool. Each returns the tool wrapper's
   dict as one compact JSON text block (`_mcp_wire_result`), so `/mcp/` sends
   the same unindented JSON REST does; left a dict, FastMCP would render it
   with `indent=2`. No tool declares an outputSchema (`structured_output=False`),
   so that text block is the whole result a client receives.
5. Injects `client_session_id` for tools in `TOOLS_NEEDING_SESSION_INJECTION`
6. Registers with `mcp.tool()` decorator

**The both-places rule, now enforced:** a core tool needs a `ToolMeta` record
in `src/tool_meta.py` AND `@mcp_tool` with `register=True` (default). The
record is what puts the tool on the wire list: `TOOL_ORDER` in
`src/tool_schemas.py` is `list(WIRE_ORDER)`, the registered records in the
order they appear, and is never edited by hand. Omitting either is a startup
error as of 2026-08-29 — `_validate_consolidated_tool_order` in
`src/tool_schemas.py` refuses to build the tool list when a registered,
non-hidden, core-handler tool has no record and is therefore missing from the
derived `TOOL_ORDER`.

This used to be a silent softening: `get_tool_definitions` auto-discovered the
tool and served an open `{"properties": {}, "additionalProperties": true}`
schema. That is worse than it sounds, because `validate_params` resolves the
real `*Params` model **by tool name**, never via `TOOL_ORDER` — so the wire
advertised "any parameters accepted" and the server then rejected the call
against a schema the caller was never shown. Six tools sat in that state. The
guard originally covered action routers only, which is exactly how
single-purpose tools drifted out unnoticed.

If a tool is only ever reached through a consolidated router, the fix is
`register=False`, not a `ToolMeta` record. Plugin tools are exempt from the
guard and keep the auto-discovery path; a plugin that wants a real advertised
schema calls `register_extra_schemas`.

**One name, one home.** A name must be *either* a registered dispatch tool
*or* a `tool_stability` alias, never both — `resolve_alias` rewrites the tool
name before `TOOL_HANDLERS` is consulted, so a name that is both has an
unreachable registration. Fifteen names were in that state until 2026-08-29;
`direct_resume_if_safe` was the one where it was fatal, because its alias
target (`quick_resume`) is itself `register=False`, so every call returned
`tool_not_found_error`. `ALIAS_SHADOWS_REGISTERED_TOOL` in the tool-edge-index
audit and `test_no_alias_name_is_also_a_registered_tool` both guard this now.

### Dispatch Pipeline

When a tool is called, the dispatch entrypoint runs it through middleware steps defined in
the `middleware/` package. The pipeline runner first normalizes MCP `kwargs` wrappers so
identity and continuity inputs are visible before any session resolution or alias logic runs:

<!-- mirrors: src/mcp_handlers/middleware/__init__.py::PRE_DISPATCH_STEPS,POST_VALIDATION_STEPS,POST_EXECUTION_STEPS -->
```
unwrap_kwargs → strip_untrusted_dispatch_metadata → resolve_identity → enforce_caller_proven_identity → verify_trajectory → resolve_alias → inject_identity → validate_params
    ↓ (handler lookup)
check_rate_limit → track_patterns → handler()
    ↓ (result)
apply_experience_envelope → apply_identity_warnings
```

Pre-dispatch and post-validation steps are `async (name, arguments, ctx) → (name, arguments, ctx) | list[TextContent]`;
returning a list short-circuits with that error response. The `POST_EXECUTION_STEPS`
run over the handler *result* with signature `(name, arguments, ctx, result) → result`.
State flows via the `DispatchContext` dataclass.

---

## Consolidated Tools

To reduce cognitive load, related tools are consolidated into single tools with an `action`
parameter. Action counts drift as tools evolve — the authoritative list is the `actions={}`
map each router passes in `src/mcp_handlers/consolidated.py` (and `TOOL_EDGE_INDEX.md`
renders it). As of 2026-12-16:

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

Use the action-router helper in `src/mcp_handlers/consolidated.py` — no manual if/elif needed:

```python
from .decorators import action_router

handle_my_group = action_router(
    "my_group",
    actions={
        "action1": handle_individual_tool_1,
        "action2": handle_individual_tool_2,
    },
    timeout=30.0,
    description="Unified my_group operations.",  # prose ONLY — the router derives
                                                 # and appends the action list itself;
                                                 # do NOT hand-list actions here
    default_action="action1",                    # Optional: used when action is missing
    param_maps={"action2": {"q": "query"}},      # Optional: remap params per action
    pre_onboard_actions={"action1"},             # Actions callable WITHOUT a bound
                                                 # identity; everything else is
                                                 # identity-gated (#425). Omit = all gated.
    examples=["my_group(action='action1')"],     # Optional: shown in error messages
)
```

The action-router helper handles action extraction, validation, error messages with valid
actions + examples, parameter remapping, and MCP registration. Think about
`pre_onboard_actions` deliberately: 7 of the 8 live routers use it — `export` is the one
that does not — and omitting it gates every action behind the strict-identity check.

Individual handlers should use `register=False`:
```python
@mcp_tool("individual_tool_1", timeout=10.0, register=False)
async def handle_individual_tool_1(arguments: Dict[str, Any]) -> Sequence[TextContent]:
    # Still works, just not exposed to MCP clients directly
    ...
```

Add backward-compat aliases in `tool_stability.py`:
```python
"individual_tool_1": ToolAlias(
    old_name="individual_tool_1",
    new_name="my_group",
    reason="consolidated",
    deprecated_since=datetime(2026, 9, 7),  # the day the old name stopped being canonical
    migration_note="Use my_group(action='action1')",
    inject_action="action1",  # Auto-inject action param for the alias
),
```

---

## @mcp_tool Decorator Parameters

```python
@mcp_tool(
    name="tool_name",           # Tool name (defaults to function name without 'handle_')
    timeout=30.0,               # Timeout in seconds (None: a gateway delegates enforcement)
    description="...",          # Tool description (defaults to docstring)
    deprecated=False,           # Mark as deprecated
    hidden=False,               # Hide from list_tools (still callable)
    superseded_by="new_tool",   # What replaced this tool
    register=True,              # If False, NOT exposed to MCP clients
    requires_identity="required",  # "required" | "pre_onboard" | "scoped" (#425)
    requires_verdict="baseline",   # "baseline" | "high": tool-level stakes (#775)
    known_actions=None,         # A non-router tool's bounded action vocabulary
)
```

- `requires_identity`: `"required"` (the default) needs a bound identity;
  `"pre_onboard"` is for protocol-inspection and identity-lifecycle tools,
  callable unbound; `"scoped"` is admin-token gated on a separate auth path.
- `requires_verdict`: the tool-level stakes escape hatch for a single-purpose
  tool. `"high"` wins outright: the resolver returns it before consulting
  `stakes_table.py`, so a tool declared high is high for every action. With the
  default `"baseline"`, `stakes_table.py` decides: the exact (tool, action)
  entry, else the tool-wide (tool, None) entry, else it fails closed to
  `"high"`.
- `known_actions`: the lowercase sub-action vocabulary that clamps the
  `tool_usage` telemetry action token (anything else is recorded as
  `action_unlisted`). `action_router` fills it from its `actions={}` map; a
  non-router tool with a bounded `action` literal (`self_recovery`) declares it
  by hand. Not a gate.

`pre_onboard_actions`, `default_action`, `reads_op_as_action` and
`source_module` are also accepted but are not for hand-authored tools: only
`action_router` passes them (the first two mirror its routing so the call-level
identity resolver routes an action-less call as the router will;
`reads_op_as_action` records that its generated handler reads `op` as a synonym
for `action`; `source_module` records the module that declared the router
rather than `decorators.py`). See *Plugin tools vs. this repo's tools* below.

(`rate_limit_exempt` was removed 2026-06-12; rate limiting is handled uniformly
by the middleware step.)

### When to use `register=False`

Use `register=False` for handlers that are:
- Called by consolidated tools (e.g., `get_dialectic_session` called by `dialectic(action='get')`)
- Internal utilities not meant for direct use
- Deprecated tools that should only work via alias resolution

**Note:** an alias does not make a `register=False` handler dispatchable — it
*rewrites the call* to the alias's `new_name` (a registered tool) and injects the
action. `TOOL_HANDLERS` is populated only from `_TOOL_DEFINITIONS`, so an alias
whose `new_name` is itself `register=False` would hit `tool_not_found_error`.

---

## Plugin tools vs. this repo's tools

`_TOOL_DEFINITIONS` describes **the running process, not the repo**. An
entry-point plugin (`governance_mcp.plugins`) registers into the same dict
through the same
`@mcp_tool` / `action_router` calls, so "registered" alone cannot answer "does
this repo ship it".

Every `ToolDefinition` therefore records `source_module`, the import path of
the module that **declared** the tool. It is filled in automatically:

- `@mcp_tool` records `func.__module__`.
- `action_router` records its **caller's** module. A router's handler is built
  inside `mcp_handlers/decorators.py`, so `handler.__module__` names governance
  for every router, a plugin's included — do not use it for provenance.

`decorators.list_plugin_registered_tools()` returns everything declared outside
the packages this repo ships: `src`, `governance_core` and `config`, the
top-level packages of `[tool.setuptools.packages.find]` in `pyproject.toml`.
`decorators._FIRST_PARTY_ROOTS` mirrors that include list (the built wheel does
not carry `pyproject.toml` to read at runtime), and `tests/test_decorators.py`
fails if they ever name different packages. Two consumers:

- `tool_schemas._is_core_handler` — only a tool this repo ships must carry a
  `ToolMeta` record (and so appear in the derived `TOOL_ORDER`); a plugin keeps
  the auto-discovery path and supplies its own schemas via
  `tool_schemas.register_extra_schemas()`.
- `tests/conftest.py::first_party_tool_surface` — a fixture that lifts foreign
  registrations out for the duration of a test, so a surface-drift assertion
  compares the surface this repo ships. `tests/test_describe_tool_drift.py` and
  `tests/test_lite_wire_surface.py` use it module-wide. Without it those tests
  depended on collection/import order: a test module that imports a plugin's
  handlers at module scope makes pytest **collection** fire that package's
  decorators before any test runs, while `TOOL_HANDLERS` snapshots the registry
  when `src.mcp_handlers` is imported. Until 2026-09-13 the Pi plugin's tests
  did exactly that, and the drift tests failed on `pi_restart_service` / `pi`
  in full local runs on machines with the plugin installed while passing
  everywhere else, CI included.

If you add a test that asserts something about the whole tool surface, request
that fixture.

---

## Session Injection

Identity is primarily UUID-based (`agent_uuid` from `onboard()`). Session injection of `client_session_id` is a legacy/external client compatibility mechanism.

**When to add a tool to `TOOLS_NEEDING_SESSION_INJECTION` (in `src/tool_registration.py`):**
- Tool needs caller identity for external/non-UUID clients
- Tool stores data associated with an agent (prefer UUID lookup when available)
- Tool needs to know "who is calling" and cannot receive `agent_uuid` directly

## Tool-Name Sets

Behavior keyed on which tool a call reaches is declared with `call_set(...)`
from `src/tool_call_sets.py`, not as a bare set of strings. During dispatch a
call is named three ways: the invoked name (possibly an alias), the registered
tool it resolves to, and the router action. A bare set holds one of those
without saying which, and silently stops matching when a call arrives under
another; the sets this replaced had drifted to pre-consolidation names that no
call reached. A `CallSet` is declared in resolved terms only (registered tool
names, and `(tool, action)` pairs for one router action) and answers
`.matches(tool_name, arguments)` through the resolver the identity and stakes
gates share, so an alias is a member exactly when its call is, before or after
`resolve_alias`. It deliberately has no `in`.

- `tests/test_tool_call_sets.py` fails on an alias, an unregistered tool, or an
  unrouted action in any declared set.
- `tests/test_no_bare_tool_name_sets.py` fails on a literal table of two or more
  tool names in `src/` that is neither a `call_set(...)` nor listed in its
  `EXCEPTIONS` with the name the table is keyed on and why.

---

## What a Parameter Description Costs

A parameter description is paid for on every `tools/list`, in every session, by
every client — before the agent has decided it wants the tool. Measured on the
FastMCP wire, 2026-09-08, before the trim below:

| Surface | Advertised cost |
|---|---|
| `sync_state` alone | 8,076 chars (~2,020 tokens) |
| `minimal` profile (5 tools) | 21,884 chars (~5,470 tokens) |
| `standard` profile (11 tools) | 43,801 chars (~10,950 tokens) |

About half of that was parameter prose. A profile cut does not touch it: a
profile removes names from the list, not words from the names that remain.
After the trim: `sync_state` 6,283 chars (~1,570 tokens), `minimal` ~4,290,
`standard` ~9,380, `lite` ~22,600 — the profile totals move -22% / -14% / -12%.

So the advertised catalog serves an **abridged** description and
`describe_tool` serves the authored one. `src/schema_brief.py` owns the rule:

- A field may carry an authored short form —
  `Field(description=..., json_schema_extra={"brief": "..."})`. It always wins,
  is not held to the budget (some parameters *are* their enum list), and the
  `brief` key never reaches a caller on any surface.
- Otherwise the description is returned whole when it already fits
  `BRIEF_BUDGET` (140 chars), and trimmed to its first sentence when it does
  not. Abbreviations ("e.g.") and single-letter initials are not sentence ends.
- A first sentence still over budget is cut on a word boundary and marked with
  an ellipsis, so a truncated description looks truncated.

The same three modes are available on `apply_field_description_mode` and on
`UNITARES_TOOL_SCHEMA_FIELD_DESCRIPTIONS`:

| Mode | Advertised |
|---|---|
| `brief` (default) | authored short form, else the first sentence |
| `full` | the complete authored text — the pre-2026-09-08 surface, byte for byte |
| `off` | no field descriptions at all (the old `UNITARES_TOOL_SCHEMA_STRIP_FIELD_DESCRIPTIONS=1`) |

`UNITARES_TOOL_SCHEMA_BRIEF_BUDGET` moves the cap. `tool_schemas.advertised_input_schema`
applies these modes to the source catalog and `describe_tool`; workflow-alias property overrides in
`src/alias_schema.py` observe the same mode, which is why they carry a `brief`
of their own.

**When you write a parameter description**, put the sentence a caller needs to
make the call first, and the caveats after. If the first sentence alone would
make the parameter unusable — it names an action but not the enum, or a shape
but not its required keys — author a `brief` rather than lengthening the
sentence. `tests/test_schema_brief.py` holds the trim to being a trim: no
parameter name, type, default or requiredness may move between `brief` and
`full`.

The complete descriptions remain on the Pydantic models and are served by
`describe_tool(tool_name=..., action=...)`. The `/mcp/` registrar advertises
the catalog schema verbatim (`src/tool_registration.py`,
`_advertise_catalog_schema`): FastMCP derives a schema from the typed wrapper's
signature, that derivation loses bounds, concrete defaults and `$defs` (finding
F12 of `docs/operations/tool-surface-audit-2026-09-12.md`), so the registrar
replaces it after registration. Dispatch validation is unchanged — the
wrapper's argument model still decides what the transport accepts, and the
handler's Pydantic model enforces the advertised bounds. Source-catalog
equality is therefore a wire check, pinned per tool and per property by
`tests/test_mcp_schema_parity.py`.

### Generated annotations and validation

`src/schema_brief.py::apply_property_title_mode` removes generated `title`
annotations by default. Catalog construction applies it upstream; the `/mcp/`
registrar hands FastMCP the catalog schema with the titles still present
(`get_tool_definitions(property_titles="keep")`) and `src/tool_mode_listing.py`
applies the policy **on every listing**, which is what keeps the switch below
reversible on that transport. The latter copies the advertised Tool objects; it
does not mutate argument models or dispatch validation. A parameter named
`title`, or a `title` inside caller defaults/examples, remains intact.

`UNITARES_TOOL_SCHEMA_PROPERTY_TITLES=keep` restores generated titles in the
current listing. It does not restore a historical payload or fingerprint
across unrelated changes. The final-listing tests check keep/strip/keep
behavior independently of catalog policy. Dropping titles preserves
validation but changes schema fingerprints.

`src/schema_brief.py::apply_null_default_mode` can remove `default: null`
annotations only when an operator explicitly sets
`UNITARES_TOOL_SCHEMA_NULL_DEFAULTS=strip`. In JSON Schema, `default` does not
participate in validation, but it is caller-visible omission/default metadata,
so the default policy keeps it. As with titles, the registrar retains null
defaults and the final listing applies the optional trim to a copied Tool
object, leaving wrapper and handler validation untouched.

The structural walk does not enter caller data under `default`,
`const`, `enum` or examples, or arbitrary extension metadata, so a payload or
plugin annotation containing a key named `default` is preserved. Parity tests
cover every description, title and null-default mode.

Measured 2026-09-20 as compact UTF-8 `ListToolsResult` JSON, with brief
descriptions and titles stripped, all 50 tools had at least one null-default
annotation (404 total):

| `/mcp/` tools/list | Null defaults kept | Null defaults stripped | Saved by stripping |
|---|---:|---:|---:|
| 50 tools, complete catalog | 145,384 B | 139,324 B | 6,060 B (4.2%) |

The default surface preserves the metadata. To reproduce the optional 6,060 B
trim:

```bash
UNITARES_TOOL_SCHEMA_NULL_DEFAULTS=strip \
  python3 scripts/diagnostics/tool_surface_cost.py --mode full --boilerplate
```

With MCP 2.1.1 and brief descriptions, measured 2026-09-12 as compact UTF-8
JSON `ListToolsResult` objects. There is one row because there is one surface:
since interface release 1.6.0 every legacy profile advertises the same
complete catalog, so the per-profile table this replaces had been reporting
sizes no deployment serves.

| `/mcp/` tools/list | Titles kept | Titles stripped | Saved by stripping |
|---|---:|---:|---:|
| 50 tools, complete catalog | 152,074 B | 138,454 B | 13,620 B |

Schema parity costs 5,395 B of that, and the trade is a judgement worth
stating rather than absorbing. Advertising the catalog verbatim grew the
stripped listing from 133,059 B, about 4%, and handed back roughly two fifths
of what title-stripping saves. What the bytes buy is 106 concrete defaults, the
bounds on seven parameters, and four nested model definitions that a `/mcp/`
client previously could not see at all. A client that cannot learn a delegated
inference times out at 420 seconds is worse off than one paying 5 KB once per
session. The alternative was not a cheaper parity but a different contract.

The earlier #2115 numbers measured the catalog rather than the MCP listing.
That distinction no longer exists, because the registrar now advertises the
catalog itself, so the two surfaces measure the same bytes. `--boilerplate`
applies the same recursive title transform to the explicitly selected layer.
The null-union experiment remains diagnostic only: unlike removing a
null-default annotation, removing the `null` type alternative changes
validation and is not applied to the server.

## What a Profile Costs

`scripts/diagnostics/tool_surface_cost.py` defaults to the final local MCP
listing, after registration and listing policy. `--surface catalog` explicitly
selects source definitions instead. Bytes include compact UTF-8 result JSON,
including SDK result metadata and separators. They exclude JSON-RPC IDs,
transport framing, compression and context added by a client. The command
constructs and lists the local server without starting its lifespan, calling
a tool, or contacting a database; it is not a deployed-server probe.

| Profile | Tools | MCP result | Estimated tokens at 4 B/token |
|---|---:|---:|---:|
| `minimal` | 5 | 14,945 B | 3,736 |
| `standard` (default) | 15 | 46,829 B | 11,707 |
| `lite` | 29 | 75,576 B | 18,894 |
| `full` | 50 | 107,189 B | 26,797 |

These are measurements under MCP 2.1.1 on 2026-09-08, with brief descriptions,
stripped titles and first-party tools. SDK versions, settings and installed
plugins can change the result. Tokens are estimates, not tokenizer counts.
`--check-ladder` checks containment of the **measured names** and increasing
bytes for `minimal < standard < lite < full`. A missing rung is unchecked and
fails the guard. Unknown profile spellings are errors, not a fallback to full.

The search alias now advertises 22 parameters rather than 36. Its subtraction
list drops 14 controls belonging to other actions (closure, synthesis, audit,
lineage and details pagination). `discovery_type`, `severity` and
`include_provenance` stay: the search parser reads all three even though the
older `ACTION_FIELDS["search"]` omitted them. The field map now includes them.
Keep-list or drop-list membership must be checked against the handler and its
helpers, not inferred from a possibly stale discovery map. This is contract
release 1.5.0; see `docs/INTERFACE_CONTRACT.md` for the exact removed names.

Against #2119 at `872349b3`, the standard result falls from 55,386 B to
46,829 B (8,557 B, 15.4%), retaining all 15 names. Use `--mode standard
--params` to locate remaining cost before designing further schema changes.
No usage count or byte budget authorizes retiring a capability.

## Hints That Name Unadvertised Tools

`dialectic` is included in `standard` (#2119), closing the concrete discovery gap where
an agent could open a review with `request_review` and then was not offered
its polling/progress actions. The router has **ten** advertised actions:
`request`, `thesis`, `antithesis`, `synthesis`, `get`, `list`, `reassign`,
`quick`, `consult` and `reconcile_effect`. This verifies advertised coverage; it does not prove a whole review
will complete successfully under every identity/state condition.

`scripts/diagnostics/hint_target_advertisement.py` produces a **static candidate
inventory**. Its `HINT_KEYS` list is a heuristic seed, not proof that a value is
serialized to a caller. It scans literals under keys such as `hint`, `next_call`,
`safe_options[*].call`, `message`, and `related_tools`; follows local bindings
and return builders; and handles nested lists/dicts/f-strings. Structured name
fields (`STRUCTURED_NAME_KEYS`: `related_tools`, `tools`, `related_to`,
`depends_on`, and the workflow lists, including the `WORKFLOWS` constant in
`introspection/tool_catalog.py`) can name tools without parentheses; a literal
list, the values of a literal dict, or a name bound to one — never an arbitrary
expression. Prose requires an adjacent `tool(` call shape, excluding the
English plural `session(s)`. The scan covers the handler tree plus
`src/tool_meta.py` (`EXTRA_SCAN_FILES`), where the `related_to` / `depends_on`
fields that `list_tools` serves under `relationships` are declared. Until
2026-09-12 bare names were admitted under `related_tools` only, and the full
`list_tools` view carried 30 dispatch-only twins in fields the scan never read
while `--fail-on-finding` reported clean; `tests/test_list_tools_names_the_wire.py`
now holds the served payload to the mount directly.
Comments and docstrings are not seed values. Dynamic string construction and
arbitrary data flow remain outside the guarantee. JSON discloses these limits.

Emitter resolution follows bare calls, import aliases and attribute calls up
to three hops. It conservatively joins same-named helpers, treats middleware
as reachable on every profile, and keeps unresolved paths. This prevents a
known operator caller from hiding a second agent caller written as
`module.helper()`. It does not prove path conditions, auth state, actual
serialization, or that an instruction is meant for this caller rather than an
operator. Those are inputs to severity review, not facts the count establishes.

Coverage is per **name and action**. Search and store may be covered by two
different aliases; an uncovered third action remains visible. JSON includes
each site's action and candidate advertised alias. Even full name/action
coverage does not establish argument or response compatibility:
`get_governance_metrics(agent_id=...)` cannot simply become
`check_working_state(agent_id=...)`, since that alias hides the field.

### Reviewed candidates and open work

`KNOWN_DEAD_ENDS` <!-- mirrors: scripts/diagnostics/hint_target_advertisement.py::KNOWN_DEAD_ENDS --> is empty. The four candidates inherited from #2119 are
resolved by the complete catalog, and the candidates the expanded inventory
then found in structured names and previously unscanned fields are resolved
too: most hints now name the advertised router and action, and the few that
named no dispatchable tool had their guidance rewritten. An entry, when one
is deliberately added, is keyed by tool, source line and action and carries
its reason. An accepted entry for one action cannot hide another at the same
line. Moved/deleted entries are reported stale.

**`--fail-on-finding` exits 0** and runs as a gate in the smoke job, so a new
candidate fails CI. A green test suite verifies scanner behavior; it does not
certify that every agent workflow is closed. Do not blindly add new findings
to the ledger or expose operator capabilities to make a count green. Assess the
receiving profile and caller, then correct actionable hints or design a
separately reviewed surface change.

---

## Verification Commands

```bash
# Check registered tools count
curl -s -X POST "http://localhost:8767/v1/tools/call" \
  -H "Content-Type: application/json" \
  -d '{"name": "list_tools", "arguments": {"lite": false}}' | \
  python3 -c "import json,sys; d=json.load(sys.stdin); print(f'Total tools: {len(d.get(\"result\",{}).get(\"tools\",[]))}')"

# Check server logs for auto-registration count
grep "AUTO_REGISTER" data/logs/mcp_server_error.log | tail -1

# Verify specific tool exists
curl -s -X POST "http://localhost:8767/v1/tools/call" \
  -H "Content-Type: application/json" \
  -d '{"name": "describe_tool", "arguments": {"tool_name": "my_new_tool"}}'

# What each profile costs on the wire, and whether the ladder still holds
python3 scripts/diagnostics/tool_surface_cost.py
python3 scripts/diagnostics/tool_surface_cost.py --check-ladder
python3 scripts/diagnostics/tool_surface_cost.py --mode standard --params
python3 scripts/diagnostics/tool_surface_cost.py --boilerplate
python3 scripts/diagnostics/tool_surface_cost.py --surface catalog --mode standard

# Hints that name a tool the profile does not advertise
python3 scripts/diagnostics/hint_target_advertisement.py --classify
python3 scripts/diagnostics/hint_target_advertisement.py --mode lite
```

---

## Summary

| Task | Files to Edit |
|------|---------------|
| Add new standalone tool | `*Params` model + `tool_descriptions.py` + `ToolMeta` record in `tool_meta.py` + handler in `mcp_handlers/<subpackage>/` |
| Add to consolidated tool | `consolidated.py` (add to `action_router` actions dict; check `pre_onboard_actions`) + `register=False` on handler |
| Add dispatch middleware step | `middleware/` package (add step module or function + wire into `PRE_DISPATCH_STEPS`, `POST_VALIDATION_STEPS`, or `POST_EXECUTION_STEPS`) |
| Tool needs session | + `TOOLS_NEEDING_SESSION_INJECTION` call set in `tool_registration.py` |
| Key behavior on which tool a call reaches | `call_set(...)` from `tool_call_sets.py`, matched with `.matches(name, arguments)` |
| Rename/deprecate tool | `tool_stability.py` (add alias) |
| Categorize / tier / classify for list_tools and tool modes | `tool_meta.py` (the tool's record) |
| Check what a profile costs, or what a hint promises | nothing to edit — run `scripts/diagnostics/tool_surface_cost.py` and `scripts/diagnostics/hint_target_advertisement.py` |

---

**Last Updated:** 2026-12-16 (re-verified against master `f4bb86ed5`: every cited path and symbol resolves, the dispatch steps match `src/mcp_handlers/middleware/__init__.py`; updated the router action counts (`knowledge` 14, `dialectic` 10, `agent` 7), the `dialectic` action list, and the `@mcp_tool` parameters `requires_identity`, `requires_verdict`, `known_actions` and the router-only ones; the dated measurement tables are left as dated records. Previous full re-verification 2026-08-16, drift list in #1702)


### Unified discovery (interface 1.6.0)

The profile measurements above are historical. Current servers expose the same
complete catalog for every legacy mode input. The cost diagnostic retains old
profile labels for compatibility comparisons; they now measure equal surfaces.
Use `--mode full` for one measurement. The first-party final MCP catalog measured
107,189 bytes of compact UTF-8 JSON during this change (50 names, transport
framing excluded). Compact descriptions and action-level detail lookup remain
the way to control schema overhead while keeping capabilities discoverable.
