from typing import Any, ClassVar, Dict, List, Literal, Mapping, Optional, Tuple, Union, get_args
from pydantic import Field, model_validator
from .mixins import AgentIdentityMixin

DiscoveryType = Literal[
    "architectural_decision", "learning", "pattern", "bug_fix",
    "refactoring", "documentation", "experiment", "question", "note", "rule",
    "insight", "bug_found", "bug", "improvement", "exploration", "observation"
]

# Enumerate the valid values IN the field description, derived from the Literal
# so describe_tool/list_tools shows an agent the accepted set upfront instead of
# only on a validation failure (Mistral dogfood UX finding 2026-06-30). Derived,
# not hand-listed, so it can't drift from the type (cf. PR #1288 same class).
_DISCOVERY_TYPE_DESC = (
    "Type of discovery. One of: " + ", ".join(get_args(DiscoveryType)) + "."
)
# Search also matches the system-generated rollup rows (VALID_DISCOVERY_TYPES in
# knowledge/handlers.py), so its filter lists them after the stored types.
_SEARCH_DISCOVERY_TYPE_DESC = (
    "Filter by type. One of: " + ", ".join(get_args(DiscoveryType))
    + "; topic_rollup matches system-generated rollups."
)

Severity = Literal["low", "medium", "high", "critical"]


def _coerce_int_default(value: Any, default: int, *, minimum: int | None = None) -> int:
    if value is None:
        return default
    try:
        coerced = int(value)
    except (TypeError, ValueError):
        return default
    if minimum is not None and coerced < minimum:
        return default
    return coerced


class StoreKnowledgeGraphParams(AgentIdentityMixin):
    """
    Store knowledge discovery/discoveries in graph
    """
    discovery_type: Optional[DiscoveryType] = Field(
        default=None,
        description=_DISCOVERY_TYPE_DESC
    )
    summary: Optional[str] = Field(
        default=None,
        description="Short description (max 200 chars)"
    )
    details: Optional[str] = Field(
        default=None,
        description="Full text/code of the discovery"
    )
    tags: Optional[List[str]] = Field(
        default_factory=list,
        description="Categorization tags"
    )
    related_to: Optional[List[str]] = Field(
        default_factory=list,
        description="IDs of related discoveries"
    )
    severity: Optional[Severity] = Field(
        default="medium",
        description="Importance/impact"
    )
    discoveries: Optional[List[dict]] = Field(
        default=None,
        description="Array of discovery objects for batch storage"
    )
    # S22 provenance — agent-knowable subset only. Harness/server-knowable
    # fields (harness, harness_id, harness_type, transport, model,
    # model_provider, tool_surface, governance_mode, verification_source,
    # episode_id, invocation_id, process_instance_id, locus, affordance_state)
    # are filled server-side by build_s22_write_context from request signals;
    # exposing them to agents invited confabulation (KG 2026-05-09T13:03 by
    # 43a2cbf9). The four kept here are author-of-intent facts that only the
    # agent can honestly supply for H5 cross-harness comparison.
    comparison_key: Optional[str] = Field(None, description="S22 H5 provenance: stable key for comparing the same bounded task across harnesses")
    task_label: Optional[str] = Field(None, description="S22 H5 provenance: human-readable bounded task label")
    task_outcome: Optional[str] = Field(None, description="S22 H5 provenance: outcome label for the bounded task")
    memory_context: Optional[str] = Field(None, description="S22 provenance: memory/KG/transcript surfaces visible to the writer")


class SearchKnowledgeGraphParams(AgentIdentityMixin):
    """
    Search knowledge graph (indexed filters; optional FTS query).
    """
    query: Optional[str] = Field(
        default=None,
        description="Optional full-text search string"
    )
    tags: Optional[List[str]] = Field(
        default_factory=list,
        description=(
            "Exact tag filter, applied in every search mode: a discovery matches "
            "when it carries any of the given tags (normalized the same way as on store)"
        ),
        json_schema_extra={
            "brief": (
                "Exact any-of tag filter, applied in every search mode "
                "(normalized as on store)."
            )
        },
    )
    created_after: Optional[str] = Field(
        default=None,
        description="ISO 8601 date string"
    )
    created_before: Optional[str] = Field(
        default=None,
        description="ISO 8601 date string"
    )
    discovery_type: Optional[str] = Field(
        default=None,
        description=_SEARCH_DISCOVERY_TYPE_DESC
    )
    agent_id_filter: Optional[str] = Field(
        default=None,
        description=(
            "Filter by author agent UUID. Preferred over the inherited "
            "agent_id field for this purpose; agent_id is kept as a fallback "
            "for existing callers."
        )
    )
    status: Optional[str] = Field(
        default=None,
        description="Filter by status (open, resolved, archived, superseded)"
    )
    severity: Optional[str] = Field(
        default=None,
        description="Filter by severity"
    )
    # Declared here for years and read by no handler, with a default of
    # created_at that would have flipped every search to time order the day it
    # was wired. `score` and `related_count` never had an implementation.
    # None means relevance; an unset default (not "relevance") so validation
    # does not turn an omitted order into an explicit one.
    sort_by: Optional[Literal["relevance", "created_at"]] = Field(
        default=None,
        description=(
            "relevance (default) or created_at: the query's full-text matches, "
            "newest first"
        ),
    )
    limit: Union[int, str, None] = Field(
        default=10,
        description="Max results (min 1; values above 100 are capped; 0 or negative is rejected)"
    )
    include_summary_only: Union[bool, str, None] = Field(
        default=False,
        description="If true, omits details field"
    )
    include_provenance: Union[bool, str, None] = Field(
        default=False,
        description="If true, includes provenance chain"
    )
    include_details: Union[bool, str, None] = Field(
        default=None,
        description=(
            "If true, includes full details for each discovery. Omit to let "
            "the server auto-include for small result sets; pass false to "
            "suppress that and get summaries only."
        ),
    )
    search_mode: Optional[Literal["auto", "fts", "semantic", "hybrid"]] = Field(
        default="auto",
        description=(
            "Force a specific retrieval mode. 'auto' picks the best available "
            "(hybrid > semantic > fts > substring). 'semantic' and 'hybrid' "
            "fail honestly when the backend has no semantic_search — the "
            "router does not silently fall back to FTS."
        ),
        json_schema_extra={
            "brief": (
                "Retrieval mode; 'auto' picks hybrid > semantic > fts > substring. "
                "'semantic'/'hybrid' fail honestly rather than falling back."
            )
        },
    )
    authority_mode: Optional[Literal["prefer_governed", "all"]] = Field(
        default="prefer_governed",
        description=(
            "Authority policy: prefer_governed down-ranks imported memory in "
            "close relevance contests and leaves it out of queryless listings; "
            "all preserves raw relevance order and lists it."
        ),
    )
    operator: Optional[Literal["AND", "OR"]] = Field(
        default=None,
        description=(
            "Boolean operator for multi-term FTS queries. Default (None) is "
            "AND with automatic OR fallback when AND returns zero results. "
            "Pass 'OR' explicitly for broad recall (skips the AND-first step)."
        ),
        json_schema_extra={
            "brief": (
                "FTS operator for multi-term queries. Default is AND with an OR "
                "fallback; pass 'OR' for broad recall."
            )
        },
    )

    @model_validator(mode='after')
    def coerce_types(self):
        if isinstance(self.limit, str):
            try:
                self.limit = int(self.limit)
            except ValueError:
                # Leave the unparseable value in place: the handler's
                # parse_limit rejects it with the accepted range. The old
                # silent `= 10` substitution answered a different question
                # than the caller asked (same class as #1733).
                pass
        if isinstance(self.include_summary_only, str):
            self.include_summary_only = self.include_summary_only.lower() in ('true', '1', 'yes')
        if isinstance(self.include_provenance, str):
            self.include_provenance = self.include_provenance.lower() in ('true', '1', 'yes')
        if isinstance(self.include_details, str):
            self.include_details = self.include_details.lower() in ('true', '1', 'yes')
        return self


class GetKnowledgeGraphParams(AgentIdentityMixin):
    """
    Get all knowledge for an agent - summaries only
    """
    tags: Optional[List[str]] = Field(
        default_factory=list,
        description="Filter by exact tags"
    )
    limit: Union[int, str, None] = Field(
        default=50,
        description="Max results to return"
    )
    
    @model_validator(mode='after')
    def coerce_types(self):
        if isinstance(self.limit, str):
            try:
                self.limit = int(self.limit)
            except ValueError:
                self.limit = 50
        return self


class ListKnowledgeGraphParams(AgentIdentityMixin):
    """
    List knowledge graph statistics (raw status aggregate).

    Numbers may differ from knowledge action=stats (which uses lifecycle
    buckets) — see #165. The response surfaces a `scope` block declaring
    the epoch_scope and including_cold settings so the difference is
    visible rather than hidden behind same-name fields.
    """
    epoch_scope: Optional[Literal["current", "all"]] = Field(
        default="current",
        description=(
            "'current' restricts to the active epoch (default); 'all' "
            "counts every epoch ever stored. AGE backend ignores this — "
            "it has no epoch property."
        ),
    )
    including_cold: Union[bool, str, None] = Field(
        default=False,
        description=(
            "Include cold-storage rows in totals and by_status. False "
            "(default) excludes them so 'active' KG counts aren't "
            "conflated with the deep-archive tier."
        ),
    )

    @model_validator(mode='after')
    def coerce_types(self):
        if isinstance(self.including_cold, str):
            self.including_cold = self.including_cold.lower() in ('true', '1', 'yes')
        return self


class UpdateDiscoveryStatusGraphParams(AgentIdentityMixin):
    """
    Update discovery status - fast graph update
    """
    discovery_id: str = Field(
        ..., description="ID of discovery to update"
    )
    new_status: Literal["active", "resolved", "superseded", "archived"] = Field(
        ..., description="New status"
    )
    superseded_by: Optional[str] = Field(
        default=None,
        description="ID of discovery that supersedes this one"
    )
    resolution_notes: Optional[str] = Field(
        default=None,
        description="Notes on how/why this was resolved"
    )


class GetDiscoveryDetailsParams(AgentIdentityMixin):
    """
    Get full details for a specific discovery
    """
    discovery_id: str = Field(
        ..., description="ID of discovery"
    )
    offset: Union[int, str, None] = Field(
        default=0,
        description="Character offset for details pagination"
    )
    length: Union[int, str, None] = Field(
        default=2000,
        description="Max characters to return for details pagination"
    )
    fetch_chain: Union[bool, str, None] = Field(
        default=False,
        description="If true, fetches the full discussion chain linked to this item"
    )
    include_provenance: Union[bool, str, None] = Field(
        default=False,
        description="If true, fetches lineage and temporal ordering metadata"
    )
    
    @model_validator(mode='after')
    def coerce_types(self):
        self.offset = _coerce_int_default(self.offset, 0, minimum=0)
        self.length = _coerce_int_default(self.length, 2000, minimum=1)
        if isinstance(self.fetch_chain, str):
            self.fetch_chain = self.fetch_chain.lower() in ('true', '1', 'yes')
        if isinstance(self.include_provenance, str):
            self.include_provenance = self.include_provenance.lower() in ('true', '1', 'yes')
        return self


class AnswerQuestionParams(AgentIdentityMixin):
    """
    Answer a question in the knowledge graph
    """
    question: str = Field(
        ..., description="Text of question to answer"
    )
    answer: str = Field(
        ..., description="Your answer"
    )
    tags: Optional[List[str]] = Field(
        default_factory=list,
        description="Tags"
    )


class LeaveNoteParams(AgentIdentityMixin):
    """
    Leave a quick note in the knowledge graph
    """
    summary: str = Field(
        ..., description="Note text"
    )
    tags: Optional[List[str]] = Field(
        default_factory=list,
        description="Tags"
    )
    # S22 provenance - agent-knowable subset only. Keep parity with
    # StoreKnowledgeGraphParams and KnowledgeParams so knowledge(action="note")
    # can preserve dogfood diagnostic provenance instead of silently dropping it.
    comparison_key: Optional[str] = Field(None, description="S22 H5 provenance: stable key for comparing the same bounded task across harnesses")
    task_label: Optional[str] = Field(None, description="S22 H5 provenance: human-readable bounded task label")
    task_outcome: Optional[str] = Field(None, description="S22 H5 provenance: outcome label for the bounded task")
    memory_context: Optional[str] = Field(None, description="S22 provenance: memory/KG/transcript surfaces visible to the writer")


class CleanupKnowledgeGraphParams(AgentIdentityMixin):
    """
    Run knowledge graph lifecycle cleanup
    """
    dry_run: Union[bool, str, None] = Field(
        default=True,
        description="If true, returns what WOULD be archived without modifying"
    )
    
    @model_validator(mode='after')
    def coerce_booleans(self):
        if isinstance(self.dry_run, str):
            self.dry_run = self.dry_run.lower() in ('true', '1', 'yes')
        return self


class KnowledgeParams(AgentIdentityMixin):
    """Knowledge graph parameters."""
    # Which of these flat parameters each action uses. The wire schema stays
    # flat (the MCP wrapper builds its argument model from top-level
    # properties), so this is the only machine-readable statement of the
    # per-action contract; describe_tool(action=...) serves it and
    # tests/test_router_action_fields.py holds it to the routing table.
    # Identity and session parameters are common to every action and are
    # not repeated here (schemas/router_actions.COMMON_ROUTER_FIELDS).
    # Each tuple lists the action's primary parameters first: describe_tool's
    # lite view of an action shows the first few
    # (router_actions.action_fields_by_priority). Each also lists every
    # parameter its handler reads, which
    # tests/test_describe_lite_action_parameters.py derives from the handler
    # source; update's summary, discovery_type and tags, store's status, and
    # the limit that get and synthesize read were missing until 2026-09-26.
    ACTION_FIELDS: ClassVar[Mapping[str, Tuple[str, ...]]] = {
        "store": (
                "summary", "details", "content", "discovery_type", "severity",
                "tags", "related_files", "confidence", "auto_link_related",
                "supersedes", "response_to", "task_label", "task_outcome",
                "memory_context", "status",
        ),
        "search": (
                "query", "discovery_id", "tags", "discovery_type", "status", "response_mode",
                "severity", "limit", "search_mode", "include_details",
                "include_archived", "include_cold", "exclude_agent_labels",
                "min_similarity", "operator", "include_provenance",
                "agent_id_filter", "authority_mode", "semantic", "sort_by",
                "created_after", "created_before", "recency_half_life_days",
        ),
        "get": (
                "discovery_id", "include_details", "include_provenance",
                "include_response_chain", "response_mode", "limit",
        ),
        "list": (
                "limit", "offset", "including_cold", "status", "response_mode",
                "epoch_scope",
        ),
        "update": (
                "discovery_id", "status", "resolution_notes", "closure_class",
                "closure_evidence", "superseded_by", "summary", "details",
                "content", "severity", "discovery_type", "tags",
        ),
        "details": (
                "discovery_id", "length", "offset", "max_chain_depth",
                "response_chain_limit", "response_chain_offset",
                "include_response_chain", "response_mode",
        ),
        "note": (
                "summary", "content", "tags", "response_to", "memory_context",
        ),
        "cleanup": (
                "dry_run",
        ),
        "synthesize": (
                "topic", "min_members", "limit", "use_llm", "dry_run",
        ),
        "stats": (
                "response_mode",
        ),
        "supersede": (
                "discovery_id", "supersedes_id", "resolution_notes",
        ),
        "promote": (
                "discovery_id", "evidence_ids", "summary", "details",
                "content", "discovery_type", "severity", "tags",
                "related_files", "confidence", "verification_basis",
                "decision_standard", "task_label", "task_outcome",
                "memory_context",
        ),
        "notices": ("acknowledge", "acknowledge_gap", "muted"),
        "audit": (
                "scope", "top_n", "use_model", "comparison_key",
                "exclude_types", "exclude_tags",
        ),
    }
    # Parameters an action's handler refuses to run without, although the
    # flat wire schema can only mark `action` required. describe_tool's lite
    # view lists them as required at call time.
    # tests/test_describe_lite_action_parameters.py holds each entry to its
    # handler: every name here must be refused when missing, and every
    # require_argument the handler reaches must be named here.
    ACTION_REQUIRED_FIELDS: ClassVar[Mapping[str, Tuple[str, ...]]] = {
        "store": ("summary",),
        "update": ("discovery_id",),
        "details": ("discovery_id",),
        "note": ("summary",),
        "supersede": ("discovery_id", "supersedes_id"),
        "promote": (
                "discovery_id", "evidence_ids", "summary",
                "verification_basis", "decision_standard",
        ),
    }
    action: Literal["store", "search", "get", "list", "update", "details", "note", "cleanup", "synthesize", "stats", "supersede", "promote", "audit", "notices"] = Field(..., description="Operation to perform")
    acknowledge: Optional[List[str]] = Field(
        None, max_length=3,
        description="For notices: exact revision UUIDs actually received, at most 3. Read never acknowledges; stale receipts cannot consume a newer revision.")
    acknowledge_gap: Optional[str] = Field(
        None, description="For notices: acknowledge this exact gap token only after rescanning relevant rows.")
    muted: Optional[bool] = Field(
        None, description="For notices: mute/unmute automatic delivery to your proved process UUID. Backlog remains bounded; no wake or identity inheritance.")
    response_mode: Literal["full", "compact", "lean"] = Field(
        default="full",
        description=(
            "Response envelope for read actions search/get/details/stats. "
            "compact and lean retain the caller UUID plus tier/caller_proven "
            "assurance while omitting repeated identity_context. The default "
            "is full; write actions always keep the full attribution envelope."
        ),
        json_schema_extra={
            "brief": (
                "Read-envelope for search/get/details/stats; compact and lean "
                "drop repeated identity_context. Default full."
            )
        },
    )
    query: Optional[str] = Field(None, description="Search query (for action=search)")
    content: Optional[str] = Field(None, description="Extended content/details (for action=store, note, or promote)")
    details: Optional[str] = Field(None, description="Extended details for discovery (for action=store or promote). Alias: content")
    summary: Optional[str] = Field(None, description="Discovery summary (for action=store or promote)")
    discovery_type: Optional[str] = Field(
        None,
        # Not required: the store handler defaults an omitted type to note
        # (_parse_single_store_request). It said "Required for action=store" until
        # 2026-09-26. Four actions read it, each differently: store defaults it to
        # note, promote to insight (handle_promote_memory_claim), update retypes
        # the finding only when it is passed (_apply_update_metadata_fields), and
        # search filters by it. update_finding carries its own text
        # (ALIAS_SCHEMA_PROPERTY_OVERRIDES), since "defaults to note" is false there.
        description=(
            "Discovery type. action=store defaults it to note and promote to "
            "insight; update sets a new type (omitted keeps the stored one); "
            "search filters by it. One of: "
            + ", ".join(get_args(DiscoveryType)) + "."
        ),
        # The list IS the description here, so the authored brief keeps it and
        # spends its savings on the framing instead. An authored brief is a
        # deliberate choice and is not held to BRIEF_BUDGET. The default stays
        # in the full text (describe_tool): the brief never said the type is
        # required, the schema does not require it, and the progressive
        # surface has no bytes to spare.
        json_schema_extra={
            "brief": "action=store; one of " + ", ".join(get_args(DiscoveryType)) + ".",
        },
    )
    response_to: Optional[dict] = Field(
        None,
        description=(
            "Typed response link {discovery_id, response_type} for threaded "
            "store/note writes. response_type is one of extend, question, "
            "disagree, support, answer, follow_up, correction, elaboration, "
            "supersedes"
        ),
    )
    tags: Optional[List[str]] = Field(
        None,
        description=(
            "Tags for the discovery (action=store, note). For action=search: an exact "
            "filter in every search mode, matching any of the given tags (normalized)"
        ),
        json_schema_extra={
            "brief": (
                "Tags (action=store, note); for action=search an exact any-of "
                "filter in every search mode."
            )
        },
    )
    severity: Optional[str] = Field(None, description="Severity: low, medium, high, critical (for action=store or action=update)")
    related_files: Optional[List[str]] = Field(None, description="File paths referenced by this discovery (for action=store)")
    auto_link_related: Union[bool, str, None] = Field(None, description="If false, skip automatic similar-discovery linking for action=store")
    confidence: Union[float, str, None] = Field(
        None,
        description=(
            "Writer-supplied confidence for action=store, validated to 0-1; "
            "not independently verified or adjusted by governance metrics"
        ),
    )
    discovery_id: Optional[str] = Field(None, description="Discovery ID (for get/details/update; the NEW discovery for supersede; the imported source for promote)")
    status: Optional[str] = Field(None, description="Status filter/update value (open, resolved, archived, superseded)")
    resolution_notes: Optional[str] = Field(None, description="Rationale to append when closing or updating a discovery")
    # Closure CLASS params. Without these declared here the unified tool's
    # validator strips them and the closure standard is never recorded — the
    # same silent-strip shape as the supersession-link finding below.
    closure_class: Optional[str] = Field(
        None,
        # Where the handler admits a class (_validate_closure_class): with a
        # status that admits one, or, when the call sets no status, on a row whose
        # stored status admits one. Refused on open and disputed, which clear it.
        description=(
            "By what standard this was closed (for action=update): fix_verified | "
            "unobserved | not_reproducible | obsolete | duplicate. Admitted on "
            "resolved, closed, wont_fix, superseded, archived and cold: pass it "
            "with one of those statuses, or alone on a finding that already has "
            "one. Refused on open or disputed; reopening clears it. "
            "'fix_verified' means a change is deployed AND its effect "
            "was positively observed — the old symptom merely being absent is "
            "'unobserved', not 'fix_verified'."
        ),
        json_schema_extra={
            "brief": (
                "Closing standard for action=update: fix_verified | unobserved | "
                "not_reproducible | obsolete | duplicate. 'fix_verified' needs a "
                "deployed change whose effect was observed."
            )
        },
    )
    closure_evidence: Optional[Dict[str, Any]] = Field(
        None,
        # The 8 KiB bound is MAX_CLOSURE_EVIDENCE_BYTES
        # (src/mcp_handlers/knowledge/limits.py), enforced by
        # _validate_closure_class; tests hold this text to it.
        description=(
            "Evidence for closure_class. Required keys: fix_verified needs "
            "{deployed, observed}; unobserved needs {window, instrument_check}. "
            "At most 8 KiB as JSON; longer material goes in resolution_notes."
        ),
    )
    # Supersession LINK params. Without these declared here the unified tool's
    # validator silently strips them, so the directed link is never recorded —
    # the 2026-06-21 finding (status='superseded' set, but 0 SUPERSEDES edges).
    supersedes: Optional[str] = Field(None, description="ID of an older discovery this new one replaces (for action=store)")
    superseded_by: Optional[str] = Field(None, description="ID of the discovery that supersedes this one (for action=update with status=superseded)")
    supersedes_id: Optional[str] = Field(None, description="ID of the older discovery being replaced (for action=supersede; discovery_id is the newer one)")
    agent_id: Optional[str] = Field(None, description="Filter by agent (for action=get, search; omit when using discovery_id readback)")
    agent_id_filter: Optional[str] = Field(
        None,
        description=(
            "Filter search results by author agent UUID (action=search). "
            "Takes precedence over agent_id; omit it to use the legacy agent_id filter."
        ),
    )
    limit: Optional[int] = Field(None, description="Max results (for action=search: min 1, values above 100 are capped, 0 or negative is rejected)")
    include_details: Optional[bool] = Field(None, description="Include details inline, capped at 2 KiB for imported memory; use action=details for full pages (for action=search or agent-scoped action=get)")
    include_provenance: Union[bool, str, None] = Field(None, description="Include provenance and lineage chain fields in search/details results")
    search_mode: Optional[Literal["auto", "fts", "semantic", "hybrid"]] = Field(
        None,
        description="Force retrieval mode for action=search. 'semantic' and 'hybrid' fail honestly when unsupported by the active backend.",
    )
    authority_mode: Optional[Literal["prefer_governed", "all"]] = Field(
        None,
        description=(
            "Search authority policy. Default prefer_governed down-ranks imported "
            "memory in close relevance contests and leaves it out of queryless "
            "listings; all preserves raw relevance order and lists it."
        ),
    )
    sort_by: Optional[Literal["relevance", "created_at"]] = Field(
        None,
        description=(
            "Result order for action=search. relevance (default) ranks by match "
            "quality. created_at returns the query's full-text matches newest "
            "first, so an entry written a minute ago is not buried under older, "
            "better-matching ones; it cannot be combined with "
            "search_mode=semantic or hybrid. Without a query, results are "
            "already newest first."
        ),
        json_schema_extra={"brief": "search order: relevance, or created_at (newest matches first)."},
    )
    created_after: Optional[str] = Field(
        None,
        description=(
            "ISO 8601 timestamp for action=search: only entries created after it. "
            "With no query this is the 'what is new since T' read. A timestamp "
            "without an offset is taken as UTC."
        ),
        json_schema_extra={"brief": "search: created after ISO time."},
    )
    recency_half_life_days: Optional[float] = Field(
        None,
        gt=0,
        le=36500,
        description=(
            "Opt-in recency weight for action=search with a query: each result's "
            "relevance is multiplied by 0.5 ** (age_days / this), so a result this "
            "many days old keeps half its score. Above 0, at most 36500. Off by "
            "default. Not combinable with sort_by='created_at'."
        ),
        json_schema_extra={"brief": "search: score halves per N days."},
    )
    created_before: Optional[str] = Field(
        None,
        description="ISO 8601 timestamp for action=search: only entries created before it (UTC if no offset).",
        json_schema_extra={"brief": "search: created before this ISO time."},
    )
    semantic: Union[bool, str, None] = Field(None, description="Legacy action=search toggle to force or skip semantic retrieval when supported")
    min_similarity: Union[float, str, None] = Field(None, description="Minimum cosine similarity for semantic retrieval modes")
    operator: Optional[Literal["AND", "OR"]] = Field(None, description="Boolean operator for multi-term FTS queries")
    exclude_agent_labels: Optional[List[str]] = Field(None, description="Omit search results whose writer display label matches one of these values")
    offset: Optional[int] = Field(None, description="Character offset for action=details pagination")
    length: Optional[int] = Field(None, description="Maximum details characters returned for action=details")
    include_response_chain: Union[bool, str, None] = Field(None, description="Include typed response chain for action=details")
    max_chain_depth: Optional[int] = Field(
        None,
        ge=1,
        le=32,
        description="Maximum response-chain traversal depth for action=details (1-32; default 10)",
    )
    response_chain_limit: Optional[int] = Field(
        None,
        ge=1,
        le=200,
        description="Maximum discoveries returned from a response chain (1-200; default 100)",
    )
    response_chain_offset: Optional[int] = Field(
        None,
        ge=0,
        le=10_000,
        description="Discovery offset for paginating a response chain (0-10000; default 0)",
    )
    # Recall-recovery levers for action=search. Default search excludes archived
    # and cold-storage notes; pass these to reach them when an active-tier search
    # comes up empty. The handler already honors both — they were just never
    # exposed on the unified tool (see test_knowledge_param_coverage backlog).
    include_archived: Optional[bool] = Field(None, description="Include archived discoveries in search results (default: excluded)")
    include_cold: Optional[bool] = Field(None, description="Include cold-storage (long-term) discoveries in search results (default: excluded)")
    epoch_scope: Optional[Literal["current", "all"]] = Field(None, description="Stats/list scope: current epoch only or all epochs")
    including_cold: Union[bool, str, None] = Field(None, description="Include cold-storage discoveries in action=list raw status aggregates")
    scope: Optional[Literal["open", "all", "by_agent"]] = Field(None, description="KG audit scope for action=audit")
    top_n: Optional[int] = Field(None, description="Maximum stale entries returned by action=audit")
    use_model: Union[bool, str, None] = Field(None, description="Use the local model to assess stale entries for action=audit")
    exclude_types: Optional[List[str]] = Field(
        None,
        max_length=50,
        description=(
            "action=audit: entry types to leave out of top_stale, applied before "
            "the list is cut to top_n. Bucket counts still include them."
        ),
        json_schema_extra={"brief": "audit: types left out of top_stale."},
    )
    exclude_tags: Optional[List[str]] = Field(
        None,
        max_length=50,
        description=(
            "action=audit: tags to leave out of top_stale, applied before the "
            "list is cut to top_n; * matches any run of characters within a tag "
            "(source-*-memory). Bucket counts still include them."
        ),
        json_schema_extra={"brief": "audit: tags left out of top_stale; * wildcard."},
    )
    dry_run: Union[bool, str, None] = Field(None, description="Dry run mode (for action=cleanup, synthesize)")
    # Synthesis (action=synthesize): roll discoveries up into topic summaries.
    topic: Optional[str] = Field(None, description="Synthesize just this one tag/topic (for action=synthesize). Omit to sweep the densest topics.")
    min_members: Optional[int] = Field(None, description="Minimum discoveries a topic needs before it is rolled up (for action=synthesize, default 3)")
    use_llm: Union[bool, str, None] = Field(None, description="Use the local LLM for the rollup narrative (for action=synthesize, default true; falls back to deterministic when unreachable)")
    evidence_ids: Optional[List[str]] = Field(
        None,
        description="Native or already-governed KG discovery IDs that corroborate the imported source (action=promote)",
    )
    verification_basis: Optional[str] = Field(
        None,
        description="What was checked and observed before promotion (action=promote)",
    )
    decision_standard: Optional[str] = Field(
        None,
        description="The predeclared standard under which evidence was accepted (action=promote)",
    )
    # S22 provenance - agent-knowable subset only. See StoreKnowledgeGraphParams
    # above for the dropped-field rationale.
    comparison_key: Optional[str] = Field(None, description="S22 H5 provenance: stable key for comparing the same bounded task across harnesses")
    task_label: Optional[str] = Field(None, description="S22 H5 provenance: human-readable bounded task label")
    task_outcome: Optional[str] = Field(None, description="S22 H5 provenance: outcome label for the bounded task")
    memory_context: Optional[str] = Field(None, description="S22 provenance: memory/KG/transcript surfaces visible to the writer")

    @model_validator(mode='after')
    def coerce_booleans(self):
        if isinstance(self.dry_run, str):
            self.dry_run = self.dry_run.lower() in ('true', '1', 'yes')
        if isinstance(self.use_llm, str):
            self.use_llm = self.use_llm.lower() in ('true', '1', 'yes')
        if isinstance(self.use_model, str):
            self.use_model = self.use_model.lower() in ('true', '1', 'yes')
        if isinstance(self.include_provenance, str):
            self.include_provenance = self.include_provenance.lower() in ('true', '1', 'yes')
        if isinstance(self.auto_link_related, str):
            self.auto_link_related = self.auto_link_related.lower() in ('true', '1', 'yes')
        if isinstance(self.semantic, str):
            self.semantic = self.semantic.lower() in ('true', '1', 'yes')
        if isinstance(self.min_similarity, str):
            try:
                self.min_similarity = float(self.min_similarity)
            except ValueError:
                self.min_similarity = None
        if isinstance(self.confidence, str):
            try:
                self.confidence = float(self.confidence)
            except ValueError:
                self.confidence = None
        if isinstance(self.include_response_chain, str):
            self.include_response_chain = self.include_response_chain.lower() in ('true', '1', 'yes')
        if isinstance(self.including_cold, str):
            self.including_cold = self.including_cold.lower() in ('true', '1', 'yes')
        if self.action == "details":
            self.offset = _coerce_int_default(self.offset, 0, minimum=0)
            self.length = _coerce_int_default(self.length, 2000, minimum=1)
        return self
