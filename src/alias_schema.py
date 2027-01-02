"""Dependency-light workflow-alias schema policy.

This module is shared by production registration, ``describe_tool``, and the
standalone tool-surface audit. Keep it free of server/runtime imports so the
audit works in the repository's minimal development environment.
"""

from __future__ import annotations

import copy

from src.schema_brief import (
    BRIEF_BUDGET,
    DEFAULT_FIELD_DESCRIPTION_MODE,
    apply_field_description_mode,
    resolve_brief_budget,
    resolve_field_description_mode,
)


# Subtraction is the compatibility-safe policy for established read aliases:
# every listed field belongs to another action and is never read by the pinned
# action or its helpers. Do not derive this list from ACTION_FIELDS alone: that
# discovery map can lag the handler (search's provenance/type/severity did).
ALIAS_SCHEMA_DROP = {
    "search_shared_memory": frozenset({
        "acknowledge",
        "acknowledge_gap",
        "muted",
        "content",
        "summary",
        "details",
        "supersedes",
        "supersedes_id",
        "superseded_by",
        "resolution_notes",
        "related_files",
        "response_to",
        "task_label",
        "task_outcome",
        "auto_link_related",
        "comparison_key",
        "closure_class",
        "closure_evidence",
        "confidence",
        "dry_run",
        "include_response_chain",
        "including_cold",
        "length",
        "max_chain_depth",
        "response_chain_limit",
        "response_chain_offset",
        "memory_context",
        "min_members",
        "top_n",
        "exclude_types",
        "exclude_tags",
        "topic",
        "use_llm",
        "use_model",
        # Read only by other actions' handlers (2026-09-25): offset by
        # details, epoch_scope by list, scope by audit, and the three
        # promotion receipt fields by promote. The search parser reads none
        # of them, directly or through request.arguments.
        "offset",
        "epoch_scope",
        "scope",
        "evidence_ids",
        "verification_basis",
        "decision_standard",
    }),
}


# Keep-lists define task verbs whose public wire contract intentionally spans
# fewer fields than their implementation router. Names are router parameters;
# identity plumbing is restored separately below.
ALIAS_SCHEMA_KEEP = {
    "store_finding": frozenset({
        "summary",
        "details",
        "content",
        "discovery_type",
        "severity",
        "tags",
        "comparison_key",
        "memory_context",
        "task_label",
        "task_outcome",
        # A linked record in one call (2026-10-16 dogfood read, item 5):
        # before this, linking needed describe_tool plus
        # use_tool(tool_name='knowledge', action='store'), about 10.6 KB.
        "response_to",
        # Supersede a stale finding in one direct store_finding(...) call
        # instead of FastMCP silently discarding `supersedes` and forcing a
        # two-step describe_tool + use_tool(knowledge, action='store') fallback.
        "supersedes",
    }),
    "update_finding": frozenset({
        "discovery_id",
        "status",
        "details",
        "content",
        "resolution_notes",
        "summary",
        "severity",
        "discovery_type",
        "tags",
        "superseded_by",
        # Declared since the class is stored (interface contract 1.20.0).
        # Before that FastMCP dropped both from a direct /mcp/ call, and only
        # knowledge(action='update') carried them to the handler.
        "closure_class",
        "closure_evidence",
    }),
    "request_review": frozenset({
        "issue_description",
        "reason",
        "reasoning",
        "root_cause",
        "proposed_conditions",
        "reviewed_work_author_agent_ids",
        "use_brief_as_thesis",
    }),
}


# These pinned actions require an input that the multi-action router must keep
# optional. Promote it only on the alias, so callers and the typed MCP wrapper
# can reject missing/null inputs before dispatch. Keep this module runtime-free.
ALIAS_SCHEMA_REQUIRED = {
    "store_finding": ("summary",),
    "update_finding": ("discovery_id",),
}


# Two values repeated from runtime modules rather than imported, because this
# module stays free of runtime imports so the standalone tool-surface audit can
# load it. tests/test_mcp_schema_parity.py pins each to its source so neither can
# drift: the regex to schemas/core.UNIT_INTERVAL_STRING_PATTERN, the levels to
# support/param_normalization.NAMED_LEVELS.
UNIT_INTERVAL_STRING_PATTERN = r"^(0(\.\d+)?|1(\.0+)?|\.\d+)$"

# The named levels sync_state's complexity normalizer maps into 0-1.
SYNC_STATE_COMPLEXITY_NAMED_LEVELS = (
    "complex",
    "critical",
    "high",
    "low",
    "medium",
    "minimal",
    "moderate",
    "simple",
    "trivial",
    "very_high",
)

# Overrides carry the same authoring shape as a Pydantic Field: `description`
# is the full text describe_tool serves, and an optional `brief` is the
# authored short form the advertised wire serves instead (src/schema_brief.py).
ALIAS_SCHEMA_PROPERTY_OVERRIDES = {
    # The canonical process_agent_update advertises complexity as a number in
    # 0-1 or a numeric string in 0-1, because that is all the canonical model
    # accepts. sync_state accepts more: its normalizer maps a named level to a
    # number BEFORE validation, so the named levels are advertised here as well.
    # This override replaces the whole anyOf, so it repeats the two canonical
    # branches rather than adding to them.
    #
    # The named levels nest inside the one string branch rather than forming a
    # second one. The MCP transport builds its argument model from this schema,
    # one Python type per top-level branch, so a second string branch gave that
    # model a second `str` member, and a list or object was then refused with
    # the same string error twice. Nested, the top-level branches stay number,
    # string and null: the union the transport built before, error for error.
    #
    # Deliberately narrow, so the advertised schema stays a subset of what is
    # accepted. `complexity` only: nothing normalizes `confidence`, so it keeps
    # the canonical schema. And the named-level enum only: the normalizer also
    # accepts {"value": N, "scale": M}, but its `value <= scale` rule cannot be
    # written in JSON Schema, so advertising that object would call refused
    # values legal.
    "sync_state": {
        "complexity": {
            "anyOf": [
                {"type": "number", "minimum": 0.0, "maximum": 1.0},
                {
                    "type": "string",
                    "anyOf": [
                        {"type": "string", "pattern": UNIT_INTERVAL_STRING_PATTERN},
                        {"type": "string", "enum": list(SYNC_STATE_COMPLEXITY_NAMED_LEVELS)},
                    ],
                },
                {"type": "null"},
            ],
        },
        # The alias's own default (ToolAlias.default_response_mode), so a
        # client that fills in advertised defaults asks for the receipt rather
        # than the canonical 'auto'.
        "response_mode": {"default": "receipt"},
        "ethical_drift": {
            "description": "Optional legacy 3-float drift signal [0..1]; omit on normal check-ins.",
            "brief": "Optional legacy 3-float drift signal [0..1]; omit on normal check-ins.",
        },
        "auto_export_on_significance": {
            "description": (
                "Opt-in: write a session snapshot when this check-in hits a "
                "notable verdict shift or risk threshold transition."
            ),
            "brief": "Opt-in: write a session snapshot on a notable verdict or threshold transition.",
        },
        "sensor_data": {
            "description": (
                "Embodied or hardware agents only: physical sensor readings. "
                "Omit for software agents."
            ),
            "brief": "Embodied/hardware agents only: physical sensor readings. Omit for software agents.",
        },
        "logprobs": {
            "description": (
                "Optional per-token log-probabilities from the generating "
                "model for tier-1 uncertainty estimation."
            ),
            "brief": "Optional per-token log-probabilities from the generating model.",
        },
    },
    "start_session": {
        "$defs": {
            "BootstrapStateParams": {
                "context": {
                    "description": "Optional bootstrap context or provenance metadata.",
                    "brief": "Optional bootstrap context or provenance metadata.",
                },
                "ethical_drift": {
                    "description": "Optional legacy 3-float drift signal [0..1]; omit on normal sessions.",
                    "brief": "Optional legacy 3-float drift signal [0..1].",
                },
            },
        },
    },
    "check_working_state": {
        "verbosity": {
            "description": (
                "Tier: minimal (default operational summary); standard (adds "
                "state-estimator readings and guidance under raw_governance); "
                "full (complete canonical diagnostics)."
            ),
            "brief": (
                "Tier: minimal (default operational summary); standard: "
                "state-estimator readings and guidance; full: diagnostics."
            ),
        },
    },
    "record_result": {
        "include_semantics": {
            "description": (
                "When true, include extended state-estimator role metadata "
                "under raw_governance."
            ),
            "brief": "When true, include extended state-estimator role metadata.",
        },
    },
    "search_shared_memory": {
        # The router's text for these cites get/list/update; this alias only
        # searches, so describe them as search filters.
        "agent_id": {
            "description": "Filter by author agent; agent_id_filter wins if both are set.",
        },
        "status": {
            "description": "Filter by status: open, resolved, archived, superseded.",
        },
        "query": {
            "description": "Search text.",
        },
        "discovery_id": {
            "description": (
                "Open one finding's full details by discovery_id (omit query). "
                "Replaces a separate use_tool(tool_name='knowledge', arguments={'action': 'details', ...}) round trip."
            ),
            "brief": "Open one finding's full details by ID (omit query).",
        },
        "response_mode": {
            "default": "lean",
            "description": (
                "Friendly read-envelope mode. Defaults to lean: one-line result "
                "digests with a single relevance score and no repeated identity, "
                "detail previews, or score maps. Compact retains more diagnostics; "
                "full includes raw_governance with the complete result set."
            ),
            "brief": (
                "Read-envelope mode. Default lean: one-line digests; compact adds "
                "diagnostics, full adds raw_governance."
            ),
        },
        "include_details": {
            "description": (
                "Inline details require response_mode='full'; imports are capped at 2 KiB. "
                "Compact/lean search suppresses detail serialization upstream "
                "and returns bounded previews; open one result directly with "
                "search_shared_memory(discovery_id='...')."
            ),
            "brief": (
                "Inline details need response_mode='full'; else pass discovery_id."
            ),
        },
        # The router's text for these describes the store action (discovery_type
        # lists every writable type) or names several actions at once. On the
        # search alias each is only a filter.
        "discovery_type": {
            "description": (
                "Filter results by discovery type, e.g. bug_found, insight, "
                "architectural_decision."
            ),
            "brief": "Filter by discovery type, e.g. bug_found.",
        },
        "tags": {
            "description": "Exact any-of tag filter, applied in every search mode.",
            "brief": "Exact any-of tag filter.",
        },
        "severity": {
            "description": "Filter by severity: low, medium, high, critical.",
        },
        # Advertised briefs only; each description keeps the router's text,
        # so describe_tool loses nothing. These paid for sort_by /
        # created_after / created_before (2026-09-27), which the progressive
        # surface had no headroom left to absorb.
        "authority_mode": {
            "description": (
                "Search authority policy. Default prefer_governed down-ranks "
                "imported memory in close relevance contests and leaves it out "
                "of queryless listings; all preserves raw relevance order and "
                "lists it."
            ),
            "brief": "prefer_governed (default) down-ranks imported memory and omits it from queryless listings; all keeps raw order.",
        },
        "search_mode": {
            "description": (
                "Force retrieval mode for action=search. 'semantic' and 'hybrid' "
                "fail honestly when unsupported by the active backend."
            ),
            "brief": "auto, or force fts/semantic/hybrid.",
        },
        "agent_id_filter": {
            "description": (
                "Filter search results by author agent UUID (action=search). "
                "Takes precedence over agent_id; omit it to use the legacy "
                "agent_id filter."
            ),
            "brief": "Author agent UUID filter; wins over agent_id.",
        },
        "semantic": {
            "description": (
                "Legacy action=search toggle to force or skip semantic retrieval "
                "when supported"
            ),
            "brief": "Legacy semantic on/off toggle.",
        },
        "limit": {
            "description": (
                "Max results (for action=search: min 1, values above 100 are "
                "capped, 0 or negative is rejected). search_shared_memory's "
                "bounded tiers show three digests and list up to 17 further "
                "results as one-line more_results rows; limit=3 or less omits "
                "those rows"
            ),
            "brief": "Max results, 1-100 (more is capped).",
        },
        "include_provenance": {
            "description": "Include provenance and lineage chain fields in search/details results",
            "brief": "Add provenance fields.",
        },
        "include_cold": {
            "description": "Include cold-storage (long-term) discoveries in search results (default: excluded)",
            "brief": "Include cold-storage rows.",
        },
        "include_archived": {
            "description": "Include archived discoveries in search results (default: excluded)",
            "brief": "Include archived rows.",
        },
        "min_similarity": {
            "description": "Minimum cosine similarity for semantic retrieval modes",
            "brief": "Semantic similarity floor.",
        },
    },
    # The router's discovery_type text leads with store, which defaults an
    # omitted type to note. update_finding pins action=update, where an omitted
    # type keeps the stored one (_apply_update_metadata_fields sets `type` only
    # when discovery_type is passed); it validates against the same set store
    # does (VALID_DISCOVERY_TYPES).
    "update_finding": {
        "agent_id": {
            "description": (
                "Leave unset; the bound session is the writer. Editing at or "
                "into high/critical severity requires a session bound to a "
                "registered agent."
            ),
            "brief": "Leave unset; the bound session is the writer.",
        },
        "discovery_id": {
            "description": (
                "ID of the existing discovery to update (required; returned by "
                "store_finding or search_shared_memory)."
            ),
            "brief": "Discovery ID to update (required).",
        },
        "status": {
            "description": (
                "New status for this finding (open, resolved, closed, wont_fix, "
                "disputed, archived, superseded); omitted keeps the stored status."
            ),
            "brief": "New status (open, resolved, closed, wont_fix, disputed, archived, superseded).",
        },
        "details": {
            "description": (
                "Replacement extended details for this finding (replaces stored "
                "details; use resolution_notes to append). Alias: content."
            ),
            "brief": "Replacement details (replaces stored details). Alias: content.",
        },
        "content": {
            "description": "Replacement extended details; alias of details.",
            "brief": "Replacement details; alias of details.",
        },
        "resolution_notes": {
            "description": (
                "Timestamped note appended to details when closing or updating "
                "this finding (repeated calls append again)."
            ),
            "brief": "Timestamped note appended to details.",
        },
        "summary": {
            "description": (
                "Replacement one-line summary for this finding; omitted keeps "
                "the stored summary."
            ),
            "brief": "Replacement summary; omitted keeps the stored one.",
        },
        "severity": {
            "description": (
                "New severity (low, medium, high, critical); omitted keeps the "
                "stored severity."
            ),
            "brief": "New severity: low, medium, high, critical.",
        },
        "discovery_type": {
            "description": (
                "New discovery type for this finding; omitted keeps the stored "
                "type. Takes the same values as store_finding's discovery_type."
            ),
            "brief": "New type; omitted keeps the stored one. Same values as store_finding.",
        },
        "tags": {
            "description": (
                "Replacement tag list for this finding (normalized; ephemeral "
                "archives after seven days); omitted keeps stored tags."
            ),
            "brief": "Replacement tags; omitted keeps stored tags.",
        },
        "superseded_by": {
            "description": (
                "ID of the newer discovery replacing this finding (use with "
                "status='superseded')."
            ),
            "brief": "Replacement discovery ID (with status='superseded').",
        },
    },
    # The router's agent_id text describes the read actions ("Filter by
    # agent"). On the store alias it names the writer, and an unbound call
    # honors it verbatim for a low/medium write (params_step keeps an explicit
    # agent_id when no session is bound), so the text steers callers away
    # from setting it. High/critical severity is refused unless the session is
    # bound to the writer (_authorize_store_discovery -> verify_agent_ownership).
    "store_finding": {
        "agent_id": {
            "description": (
                "Leave unset; the bound session is the writer. high/critical "
                "severity needs a session bound to the writing agent."
            ),
            "brief": "Leave unset; the bound session is the writer.",
        },
        # The router's text for these names the knowledge actions that share
        # the field ("for action=store or promote", "action=search") or the
        # internal spec that added it ("S22 H5 provenance"). This alias only
        # stores, so describe each as a field of the finding (same class as
        # the search alias fix in #2627).
        "summary": {"description": "One-line summary of the finding (required)."},
        "details": {"description": "Extended details. Alias: content."},
        "content": {"description": "Extended details; alias of details."},
        "discovery_type": {
            "description": (
                "One of architectural_decision, learning, pattern, bug_fix, "
                "refactoring, documentation, experiment, question, note "
                "(default), rule, insight, bug_found, bug, improvement, "
                "exploration, observation."
            ),
            # Authored, so the advertised list is not cut at the brief budget.
            "brief": (
                "One of architectural_decision, learning, pattern, bug_fix, "
                "refactoring, documentation, experiment, question, note "
                "(default), rule, insight, bug_found, bug, improvement, "
                "exploration, observation."
            ),
        },
        "tags": {
            "description": (
                "Tags for the finding; ephemeral archives it after seven days."
            ),
        },
        "severity": {"description": "low, medium, high or critical."},
        "comparison_key": {
            "description": (
                "Optional stable key for comparing the same bounded task across "
                "harnesses."
            ),
        },
        "response_to": {
            "description": (
                "Optional typed link to the finding this one answers: "
                "{discovery_id, response_type}, where response_type is one of "
                "extend, question, disagree, support, answer, follow_up, "
                "correction, elaboration, supersedes."
            ),
            "brief": (
                "Optional link {discovery_id, response_type}; type: extend, "
                "question, disagree, support, answer, follow_up, correction, "
                "elaboration, supersedes."
            ),
        },
        "supersedes": {
            "description": "ID of an older finding this one replaces.",
        },
        "task_label": {"description": "Optional readable label for the bounded task."},
        "task_outcome": {"description": "Optional outcome label for the bounded task."},
        "memory_context": {
            "description": (
                "Optional memory, knowledge-graph or transcript surfaces visible "
                "to the writer."
            ),
        },
    },
}


_ALIAS_ALWAYS_KEEP = frozenset({
    "agent_id",
    "client_session_id",
    "continuity_token",
})


def apply_alias_schema_property_overrides(
    alias_name: str,
    schema: dict,
    *,
    field_descriptions: str = DEFAULT_FIELD_DESCRIPTION_MODE,
    budget: int = BRIEF_BUDGET,
) -> None:
    """Apply documented property overrides in place when a property exists.

    These land on the already-registered wire schema, after the catalog's own
    trim has run, so they must observe the same field-description mode — an
    override is otherwise a hole in the contract that re-inflates exactly the
    aliases agents use most.
    """
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(properties, dict):
        return
    alias_overrides = ALIAS_SCHEMA_PROPERTY_OVERRIDES.get(alias_name, {})
    for parameter, updates in alias_overrides.items():
        if parameter == "$defs":
            defs = schema.get("$defs")
            if isinstance(defs, dict) and isinstance(updates, dict):
                for model_name, model_updates in updates.items():
                    model_props = (defs.get(model_name) or {}).get("properties")
                    if isinstance(model_props, dict) and isinstance(model_updates, dict):
                        for nested_param, nested_updates in model_updates.items():
                            nested_def = model_props.get(nested_param)
                            if isinstance(nested_def, dict):
                                nested_def.update(
                                    apply_field_description_mode(
                                        nested_updates, field_descriptions, budget=budget
                                    )
                                )
            continue
        definition = properties.get(parameter)
        if isinstance(definition, dict):
            definition.update(
                apply_field_description_mode(
                    updates, field_descriptions, budget=budget
                )
            )


def build_alias_input_schema(
    alias_name: str,
    actual_schema: dict,
    *,
    inject_action: bool,
    field_descriptions: str | None = None,
    budget: int | None = None,
) -> dict:
    """Return the exact alias wire schema used by registration and discovery.

    The property overrides land in the same field-description mode as the
    catalog they are applied to — ``UNITARES_TOOL_SCHEMA_FIELD_DESCRIPTIONS``
    unless a mode is passed — so the schema built here is the one every
    transport advertises. The ``/mcp/`` registrar copies it onto the registered
    tool rather than re-applying the overrides to FastMCP's regenerated schema;
    until 2026-09-11 it did the latter, which was the only reason the two
    surfaces could disagree on an alias in a non-default mode.
    """
    alias_schema = copy.deepcopy(actual_schema)
    if inject_action and alias_schema:
        properties = alias_schema.get("properties", {})
        properties.pop("action", None)
        keep = ALIAS_SCHEMA_KEEP.get(alias_name)
        if keep is not None:
            allowed = keep | _ALIAS_ALWAYS_KEEP
            dropped = frozenset(properties) - allowed
        else:
            dropped = ALIAS_SCHEMA_DROP.get(alias_name) or frozenset()
        for parameter in dropped:
            properties.pop(parameter, None)
        required = alias_schema.get("required", [])
        if "action" in required or dropped:
            alias_schema["required"] = [
                value
                for value in required
                if value != "action" and value not in dropped
            ]
    apply_alias_schema_property_overrides(
        alias_name,
        alias_schema,
        field_descriptions=resolve_field_description_mode(field_descriptions),
        budget=resolve_brief_budget(budget),
    )
    for parameter in ALIAS_SCHEMA_REQUIRED.get(alias_name, ()):
        definition = alias_schema["properties"][parameter]
        variants = definition.pop("anyOf", None)
        if variants is not None:
            non_null = [variant for variant in variants if variant.get("type") != "null"]
            if len(non_null) == 1:
                # Keep constraints from the string branch as well as the
                # property's description/title; do not replace it with bare str.
                definition.update(non_null[0])
            else:
                definition["anyOf"] = non_null
        definition.pop("default", None)
        required = alias_schema.setdefault("required", [])
        if parameter not in required:
            required.append(parameter)
    return alias_schema
