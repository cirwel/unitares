"""
Knowledge Graph - Data types and backend factory

Provides DiscoveryNode/ResponseTo data types used by all backends,
and get_knowledge_graph() factory for backend selection.

Backends:
- PostgreSQL - sole canonical backend, configured via UNITARES_KNOWLEDGE_BACKEND=postgres (or auto)
- age - deprecated 1-release alias routed to PostgreSQL (Apache AGE is no longer required)
"""

from dataclasses import dataclass, field
from typing import Dict, List, Optional, Literal, Any, get_args
from datetime import datetime, timezone
import hashlib
import json
import os
import re
import asyncio

# Import structured logging
from src.logging_utils import get_logger
logger = get_logger(__name__)


def normalize_tags(tags) -> List[str]:
    """Normalize tags to canonical form for consistent search.

    Applies: lowercase, fold any run of separators/punctuation to a single
    hyphen, strip edge hyphens, apply the formatting-layer spelling-variant
    map (``postgresql`` → ``postgres``), deduplicate while preserving order.

    This mirrors the governance-plugin client normalizer (``tag_normalize.py``)
    so tags minted server-side, by non-plugin clients, or via the direct REST
    path all converge on the same canonical form. Tag fragmentation is mostly
    a formatting problem (``Postgres`` / ``postgres`` / ``PostgreSQL`` filed
    three ways); this collapses it at every write and tag-filtered search.

    Deliberately conservative: no plural stripping (``metrics`` → ``metric``
    is lossy) and no semantic synonym merging (``auth`` vs ``identity``). The
    semantic residue is handled by the lifecycle pass via
    ``src.knowledge_ontology.apply_semantic_synonyms``, never here.

    Handles string input (JSON arrays or comma-separated) gracefully since MCP
    unified tools may pass tags as strings instead of lists.

    Examples:
        ["EISV", "eisv-dynamics", "eisv_framework"] → ["eisv", "eisv-dynamics", "eisv-framework"]
        ["bug", "Bug Fix", "bug-fix", "bug_fix"] → ["bug", "bug-fix"]
        ["Postgres", "postgres", "PostgreSQL"] → ["postgres"]
        ["node.js", "C++"] → ["node-js", "c"]
        '["ux", "identity"]' → ["ux", "identity"]
        "ux, identity" → ["ux", "identity"]
    """
    if not tags:
        return []
    from src.knowledge_ontology import SPELLING_VARIANTS
    # Handle string input: try JSON parse, then comma-split
    if isinstance(tags, str):
        import json
        try:
            parsed = json.loads(tags)
            if isinstance(parsed, list):
                tags = parsed
            else:
                tags = [str(parsed)]
        except (json.JSONDecodeError, ValueError):
            tags = [t.strip() for t in tags.split(",") if t.strip()]
    seen = set()
    result = []
    for tag in tags:
        # Lowercase and strip
        t = tag.strip().lower()
        if not t:
            continue
        # Fold any run of separators/punctuation (spaces, underscores, dots,
        # slashes, etc.) to a single hyphen. A run collapses in one pass, so
        # no separate multi-hyphen collapse is needed.
        t = re.sub(r'[^a-z0-9]+', '-', t)
        # Strip leading/trailing hyphens
        t = t.strip('-')
        if not t:
            continue
        # Formatting-layer spelling-variant map (postgresql → postgres).
        t = SPELLING_VARIANTS.get(t, t)
        if t and t not in seen:
            seen.add(t)
            result.append(t)
    return result


# Response-link and status vocabularies. Single source for the dataclass
# Literal, the handler validation sets (src/mcp_handlers/knowledge/handlers.py),
# and — via tests/test_knowledge_enum_sync.py — the SQL CHECK constraints in
# db/postgres/knowledge_schema.sql and migration 047.
ResponseType = Literal[
    "extend", "question", "disagree", "support", "answer",
    "follow_up", "correction", "elaboration", "supersedes",
]
VALID_RESPONSE_TYPES = frozenset(get_args(ResponseType))

# Input-normalization aliases for the vocabulary above. The canonical set
# mixes bare verbs ("extend") with one conjugated form ("supersedes"), so
# writers reliably type the other conjugation ("extends" — dogfood
# 2026-08-20). Accept the obvious variants at the handler boundary and store
# only canonical values; the SQL CHECK constraints and the Literal are
# unchanged.
_RESPONSE_TYPE_ALIASES = {
    "extends": "extend",
    "questions": "question",
    "disagrees": "disagree",
    "supports": "support",
    "answers": "answer",
    "follows_up": "follow_up",
    "followup": "follow_up",
    "follow-up": "follow_up",
    "corrects": "correction",
    "elaborates": "elaboration",
    "supersede": "supersedes",
}


def normalize_response_type(value: object) -> str:
    """Map a caller-supplied response_type onto the canonical vocabulary.

    Lowercases, strips, and folds common conjugation variants ("extends" →
    "extend"). Unknown values pass through unchanged so the caller's
    membership check against VALID_RESPONSE_TYPES still rejects them with
    the canonical valid-values list.
    """
    text = str(value).strip().lower()
    return _RESPONSE_TYPE_ALIASES.get(text, text)

VALID_DISCOVERY_STATUSES = frozenset({
    "open", "resolved", "archived", "disputed", "closed", "wont_fix",
    "superseded", "cold",
})

VALID_SEVERITIES = frozenset({"low", "medium", "high", "critical"})

# Status multipliers for search ranking - resolved/archived/cold entries rank lower.
# cold is long-term storage (queryable only with include_cold) and ranks below
# archived so that, when explicitly surfaced, it never outranks live tiers.
STATUS_MULTIPLIERS: Dict[str, float] = {
    "open": 1.0,
    "resolved": 0.6,
    "archived": 0.3,
    "cold": 0.2,
    "disputed": 0.5,
}


def build_discovery_metadata(discovery: "DiscoveryNode") -> Optional[Dict[str, Any]]:
    """Build canonical metadata payload for size-bound validation and legacy mirrors."""
    metadata: Dict[str, Any] = {}

    if discovery.related_to:
        metadata["related_to"] = discovery.related_to
    if discovery.references_files:
        metadata["references_files"] = discovery.references_files
    if discovery.confidence is not None:
        metadata["confidence"] = discovery.confidence
    if discovery.provenance:
        metadata["provenance"] = discovery.provenance
    if discovery.provenance_chain:
        metadata["provenance_chain"] = discovery.provenance_chain
    if discovery.response_to:
        metadata["response_to"] = {
            "discovery_id": discovery.response_to.discovery_id,
            "response_type": discovery.response_to.response_type,
        }

    return metadata or None

# Statuses that reopen a discovery. A closure class names the standard a
# closure rests on, so a row that is open again cannot keep one: migration 064
# (and 071, which kept that half) refuses a class on these two statuses. Every
# other status admits one, archived and cold included, because the lifecycle
# moves closed rows there for retention without reopening them.
CLOSURE_CLASS_CLEARING_STATUSES = frozenset({"open", "disputed"})
CLOSURE_CLASS_ADMITTING_STATUSES = VALID_DISCOVERY_STATUSES - CLOSURE_CLASS_CLEARING_STATUSES


def apply_closure_reopen_rule(updates: Dict[str, Any]) -> Dict[str, Any]:
    """Clear closure_class/closure_evidence in an update that reopens the row.

    Storage applies this to every update, so a writer that reopens a row
    without knowing about closure classes (dialectic's resolution sets
    status='open', for instance) clears the pair instead of violating
    discoveries_closure_class_requires_closed. Returns a new dict when it
    changes anything and the same dict otherwise.
    """
    if updates.get("status") not in CLOSURE_CLASS_CLEARING_STATUSES:
        return updates
    cleared = dict(updates)
    cleared["closure_class"] = None
    cleared["closure_evidence"] = None
    return cleared


def closure_evidence_to_json(value: Any) -> Optional[str]:
    """closure_evidence as the JSON text a jsonb column or AGE property stores."""
    if value is None:
        return None
    return json.dumps(value, sort_keys=True)


def closure_evidence_from_stored(value: Any) -> Optional[Dict[str, Any]]:
    """closure_evidence read back from jsonb text or an AGE string property."""
    if value is None or isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except ValueError:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


_RESOLUTION_NOTES_SPLIT_RE = re.compile(
    r"(?:\A|\n\n)Resolution notes \(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})\):\n",
    re.DOTALL,
)


def split_primary_and_resolution_notes(details: Optional[str]) -> tuple[str, str]:
    """Split discovery details into ``(primary_claim, resolution_notes_tail)``.

    Only genuine ISO-8601 UTC/offset ``Resolution notes (<iso>):`` blocks match;
    arbitrary ``Resolution notes (x):`` prose remains part of ``primary_claim``.
    """
    raw = str(details or "")
    match = _RESOLUTION_NOTES_SPLIT_RE.search(raw)
    if match is None:
        return raw, ""
    return raw[: match.start()], raw[match.start() :]


def primary_claim_details(
    details: Optional[str],
    provenance: Optional[Dict[str, Any]] = None,
) -> str:
    """Return discovery details stripped only of server-appended ``Resolution notes (<iso>)`` blocks."""
    raw = str(details or "")
    if isinstance(provenance, dict) and "server_notes_tail" in provenance:
        tail = provenance.get("server_notes_tail")
        if isinstance(tail, str) and tail and raw.endswith(tail):
            return raw[: len(raw) - len(tail)]
        return raw
    primary, _tail = split_primary_and_resolution_notes(raw)
    return primary


def compute_claim_content_sha256(
    summary: Optional[str],
    details: Optional[str],
    provenance: Optional[Dict[str, Any]] = None,
) -> str:
    """Deterministic SHA-256 over primary claim content (excluding server-appended resolution notes)."""
    canonical = json.dumps(
        {
            "summary": str(summary or "").strip(),
            "details": primary_claim_details(details, provenance).strip(),
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def is_verification_stale(
    summary: Optional[str],
    details: Optional[str],
    closure_class: Optional[str],
    closure_evidence: Optional[Dict[str, Any]],
    provenance: Optional[Dict[str, Any]] = None,
) -> bool:
    """Whether a ``fix_verified`` discovery's claim text changed after verification."""
    if closure_class != "fix_verified" or not isinstance(closure_evidence, dict):
        return False
    verified_hash = closure_evidence.get("verified_claim_sha256")
    if not isinstance(verified_hash, str) or not verified_hash.strip():
        return False
    return verified_hash.strip() != compute_claim_content_sha256(
        summary, details, provenance
    )


@dataclass
class ResponseTo:
    """Typed response link to another discovery"""
    discovery_id: str
    response_type: ResponseType

class DiscoveryIdCollision(Exception):
    """A write that must create a new discovery found its id already in use.

    Discovery ids are timestamps, so two writers can mint the same one: two
    processes in the same microsecond, or one process after its clock stepped
    back. A write path that upserts would then replace the existing entry
    without an error. Fresh-mint writers pass ``must_be_new=True`` and get
    this exception instead; nothing is written.
    """

    def __init__(self, discovery_id: str) -> None:
        super().__init__(f"discovery id {discovery_id!r} already exists")
        self.discovery_id = discovery_id


@dataclass
class DiscoveryNode:
    """Node in knowledge graph representing a single discovery"""
    id: str
    agent_id: str
    type: str  # "bug_found", "insight", "pattern", "improvement", "question", "answer"
    summary: str
    details: str = ""
    tags: List[str] = field(default_factory=list)
    severity: Optional[str] = None  # "low", "medium", "high", "critical"
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    status: str = "open"  # includes lifecycle deep-archive state "cold"
    superseded_by: Optional[str] = None  # discovery_id of the entry that superseded this one (KG hygiene v1)
    related_to: List[str] = field(default_factory=list)  # IDs of related discoveries (backward compat)
    response_to: Optional[ResponseTo] = None  # Typed response to parent discovery
    responses_from: List[str] = field(default_factory=list)  # IDs of discoveries that respond to this one (backlinks)
    references_files: List[str] = field(default_factory=list)
    resolved_at: Optional[str] = None
    updated_at: Optional[str] = None
    archived_at: Optional[str] = None
    archive_reason: Optional[str] = None
    confidence: Optional[float] = None
    # ENHANCED PROVENANCE: Agent state at time of creation (2025-12-15)
    provenance: Optional[Dict[str, Any]] = None
    # PROVENANCE CHAIN: Full lineage context for multi-agent collaboration
    provenance_chain: Optional[List[Dict[str, Any]]] = None
    # By what standard this was closed (migration 064), and the evidence for
    # it. NULL on every row closed without one, which reads as "declared no
    # standard".
    closure_class: Optional[str] = None
    closure_evidence: Optional[Dict[str, Any]] = None

    def to_dict(self, include_details: bool = True) -> dict:
        """Convert to dictionary for JSON serialization"""
        result = {
            "id": self.id,
            "agent_id": self.agent_id,
            "type": self.type,
            "summary": self.summary,
            "tags": self.tags,
            "severity": self.severity,
            "timestamp": self.timestamp,
            "created_at": self.timestamp,  # Alias for timestamp (UX consistency)
            "status": self.status,
            "related_to": self.related_to,
            "references_files": self.references_files,
            "resolved_at": self.resolved_at,
            "updated_at": self.updated_at
        }

        # Add typed response_to if present
        if self.response_to:
            result["response_to"] = {
                "discovery_id": self.response_to.discovery_id,
                "response_type": self.response_to.response_type
            }

        # Add backlinks (responses_from)
        if self.responses_from:
            result["responses_from"] = self.responses_from

        if self.confidence is not None:
            result["confidence"] = self.confidence

        if self.archived_at is not None:
            result["archived_at"] = self.archived_at

        if self.archive_reason is not None:
            result["archive_reason"] = self.archive_reason

        if self.superseded_by is not None:
            result["superseded_by"] = self.superseded_by

        # Present only on a classified row, so an unclassified read is
        # byte-identical to one from before the class was stored. The evidence
        # rides with the full record; a summary read names the class alone.
        if self.closure_class is not None:
            result["closure_class"] = self.closure_class
            if include_details and self.closure_evidence is not None:
                result["closure_evidence"] = self.closure_evidence
            if is_verification_stale(
                self.summary,
                self.details,
                self.closure_class,
                self.closure_evidence,
                self.provenance,
            ):
                result["verification_stale"] = True
                result["verification_state"] = "claim_modified_after_verification"

        # Include provenance if present (agent state at creation)
        if self.provenance:
            from src.mcp_handlers.identity.stable_session import redact_provenance

            result["provenance"] = redact_provenance(self.provenance)

        # Include provenance chain if present (lineage context)
        if self.provenance_chain:
            result["provenance_chain"] = self.provenance_chain

        if include_details:
            result["details"] = self.details
        else:
            # Include preview + has_more hint so the agent can decide whether
            # to fetch full details via knowledge(action='get', id=...).
            if self.details:
                # Function-local import to avoid a cycle with mcp_handlers.
                from src.mcp_handlers.knowledge.limits import DETAILS_PREVIEW_CHARS
                result["has_details"] = True
                if len(self.details) > DETAILS_PREVIEW_CHARS:
                    result["details_preview"] = self.details[:DETAILS_PREVIEW_CHARS] + "..."
                    result["details_length"] = len(self.details)
                    result["has_more_details"] = True
                else:
                    result["details_preview"] = self.details
                    result["has_more_details"] = False
        return result

    @classmethod
    def from_dict(cls, data: dict) -> 'DiscoveryNode':
        """Create from dictionary"""
        # Parse response_to if present
        response_to = None
        if "response_to" in data and data["response_to"]:
            resp_data = data["response_to"]
            if isinstance(resp_data, dict):
                response_to = ResponseTo(
                    discovery_id=resp_data["discovery_id"],
                    response_type=resp_data["response_type"]
                )

        return cls(
            id=data["id"],
            agent_id=data["agent_id"],
            type=data["type"],
            summary=data["summary"],
            details=data.get("details", ""),
            tags=data.get("tags", []),
            severity=data.get("severity"),
            timestamp=data.get("timestamp", datetime.now(timezone.utc).isoformat()),
            status=data.get("status", "open"),
            related_to=data.get("related_to", []),
            response_to=response_to,
            responses_from=data.get("responses_from", []),
            references_files=data.get("references_files", []),
            resolved_at=data.get("resolved_at"),
            updated_at=data.get("updated_at"),
            archived_at=data.get("archived_at"),
            archive_reason=data.get("archive_reason"),
            confidence=data.get("confidence"),
            provenance=data.get("provenance"),
            provenance_chain=data.get("provenance_chain"),
            superseded_by=data.get("superseded_by"),
            closure_class=data.get("closure_class"),
            closure_evidence=closure_evidence_from_stored(data.get("closure_evidence")),
        )


# Global graph instance (initialized on first use)
_graph_instance: Optional[Any] = None
_graph_lock: Optional[asyncio.Lock] = None  # Created lazily to avoid binding to wrong event loop
_age_deprecation_warned: bool = False


def _warn_age_deprecated() -> None:
    """Log a one-time deprecation warning when UNITARES_KNOWLEDGE_BACKEND=age is set."""
    global _age_deprecation_warned
    if not _age_deprecation_warned:
        _age_deprecation_warned = True
        logger.warning(
            "UNITARES_KNOWLEDGE_BACKEND=age is deprecated and aliased to 'postgres'; "
            "Apache AGE is no longer required"
        )


async def get_knowledge_graph() -> Any:
    """
    Get global knowledge graph instance (singleton).

    Backend selection (priority order):
    1. UNITARES_KNOWLEDGE_BACKEND env var (explicit override)
       - postgres -> unified PostgreSQL backend (canonical)
       - auto     -> resolves to PostgreSQL backend
       - age      -> deprecated 1-release alias for 'postgres'
    2. DB_BACKEND env var (implicit selection when UNITARES_KNOWLEDGE_BACKEND=auto)
       - postgres -> unified PostgreSQL backend

    If PostgreSQL is unavailable, the server fails honestly rather than
    silently degrading to an in-memory store.
    """
    global _graph_instance, _graph_lock

    # Create lock lazily in the current event loop (fixes import-time binding issue)
    if _graph_lock is None:
        _graph_lock = asyncio.Lock()

    async with _graph_lock:
        if _graph_instance is not None:
            return _graph_instance

        backend = os.getenv("UNITARES_KNOWLEDGE_BACKEND", "auto").strip().lower()
        db_backend = os.getenv("DB_BACKEND", "postgres").strip().lower()

        # Graceful 1-release deprecation alias for UNITARES_KNOWLEDGE_BACKEND=age
        if backend == "age":
            _warn_age_deprecated()
            backend = "postgres"

        # If auto and main database is PostgreSQL, use PostgreSQL for knowledge graph too
        if backend == "auto" and db_backend == "postgres":
            backend = "postgres"
            logger.info("Auto-selecting PostgreSQL knowledge backend (DB_BACKEND=postgres)")

        # Unified PostgreSQL knowledge graph backend
        if backend in ("postgres", "auto"):
            from src.local_embedding_model import local_runtime_active
            if local_runtime_active():
                from src.storage.knowledge_graph_local_search import KnowledgeGraphLocalSearch
                _graph_instance = KnowledgeGraphLocalSearch()
            else:
                from src.storage.knowledge_graph import KnowledgeGraphPostgres
                _graph_instance = KnowledgeGraphPostgres()
            await _graph_instance.load()
            logger.info("Using PostgreSQL knowledge graph backend")
            return _graph_instance

        raise RuntimeError(
            f"Unknown knowledge backend '{backend}'. "
            "Set UNITARES_KNOWLEDGE_BACKEND to 'postgres' (or 'auto')."
        )


def tag_provenance_source(
    provenance: Optional[Dict[str, Any]],
    source: str,
) -> Dict[str, Any]:
    """Attach `source` to a discovery's provenance without clobbering keys.

    Implicit writers (self_recovery, dialectic_thesis, lifecycle_op) set
    provenance.source so list/stats can split by_agent into explicit vs
    implicit buckets — the previous "phantom write" symptom (#165) was a
    side effect of implicit writes being indistinguishable from caller-
    intentional ones in the by_agent count.

    Explicit writes (`explicit_store`, `explicit_answer`, `explicit_leave_note`,
    `explicit_promotion`)
    are tagged the same way for symmetry — that way an absent provenance.source
    is unambiguously a legacy row.
    """
    base: Dict[str, Any] = dict(provenance) if provenance else {}
    base.setdefault("source", source)
    return base


# Sentinel set for `source` values that count as caller-intentional writes
# (visible in by_agent_explicit). Anything else — including absent — counts as
# implicit / legacy / unknown and is bucketed separately.
EXPLICIT_PROVENANCE_SOURCES = frozenset({
    "explicit_store",
    "explicit_answer",
    "explicit_leave_note",
    "explicit_promotion",
})


def is_explicit_source(provenance: Optional[Dict[str, Any]]) -> bool:
    """True when provenance.source declares a caller-intentional write."""
    if not provenance or not isinstance(provenance, dict):
        return False
    return provenance.get("source") in EXPLICIT_PROVENANCE_SOURCES


def selected_backend_name() -> str:
    """Resolve the active backend label without instantiating it.

    Mirrors the env-var precedence in ``get_knowledge_graph`` so health checks
    and capability probes can run inside anyio contexts where instantiating
    the backend would deadlock on asyncpg.
    """
    backend = os.getenv("UNITARES_KNOWLEDGE_BACKEND", "auto").strip().lower()
    db_backend = os.getenv("DB_BACKEND", "postgres").strip().lower()
    if backend == "age":
        _warn_age_deprecated()
        return "postgres"
    if backend == "auto" and db_backend == "postgres":
        return "postgres"
    if backend in ("postgres", "auto"):
        return "postgres"
    return backend


def backend_supports_semantic_search() -> bool:
    """True when the configured backend exposes ``semantic_search``.

    Class-level introspection — does not instantiate or touch the DB. Used by
    health checks to distinguish embedder availability (the model service is
    loadable) from semantic-search reachability (the active backend can use it).
    """
    name = selected_backend_name()
    if name == "postgres":
        from src.local_embedding_model import (
            RUNTIME_ENV,
            local_runtime_selected,
            on_private_database,
        )
        if on_private_database():
            return local_runtime_selected()
        if os.getenv(RUNTIME_ENV, "").strip().lower() == "none":
            return False
        try:
            from src.storage.knowledge_graph import KnowledgeGraphPostgres
            return hasattr(KnowledgeGraphPostgres, "semantic_search")
        except Exception:
            return False
    return False
