"""
Abstract Base Class for Database Backends

Defines the interface that database backends must implement.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence


@dataclass
class IdentityRecord:
    """Identity/agent record."""
    identity_id: int
    agent_id: str
    api_key_hash: str
    created_at: datetime
    updated_at: datetime
    status: str = "active"
    parent_agent_id: Optional[str] = None
    spawn_reason: Optional[str] = None
    disabled_at: Optional[datetime] = None
    last_activity_at: Optional[datetime] = None
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class SessionRecord:
    """Session binding record."""
    session_id: str
    identity_id: int
    agent_id: str  # Denormalized for convenience
    created_at: datetime
    last_active: datetime
    expires_at: datetime
    is_active: bool = True
    client_type: Optional[str] = None
    client_info: Dict[str, Any] = field(default_factory=dict)
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class AgentStateRecord:
    """Agent state snapshot (EISV metrics).

    Column → EISV mapping:
        DB column        Python field    EISV dimension
        ─────────────    ────────────    ──────────────
        (state_json.E)   energy          E  (Energy)
        integrity        integrity       I  (Information Integrity)
        entropy          entropy         S  (Entropy)
        volatility       void            V  (Void)

    The `stability_index` column was retired in 20684dd1 (2026-03-26) and is
    deliberately absent from this record. Migration 058 made it nullable and
    nulled the post-retirement sentinels; nothing writes or reads it. Do not
    reintroduce the field — a float here reads as a measurement, and there
    has not been one since March.
    """
    state_id: int
    identity_id: int
    agent_id: str
    recorded_at: datetime
    energy: float = 0.5
    entropy: float = 0.5
    integrity: float = 0.5
    void: float = 0.1
    regime: str = "nominal"
    coherence: float = 1.0
    epistemic_class: Optional[str] = None
    state_json: Dict[str, Any] = field(default_factory=dict)


@dataclass
class AuditEvent:
    """Audit event record."""
    ts: datetime
    event_id: str
    event_type: str
    agent_id: Optional[str] = None
    session_id: Optional[str] = None
    confidence: float = 1.0
    payload: Dict[str, Any] = field(default_factory=dict)
    raw_hash: Optional[str] = None


class DatabaseBackend(ABC):
    """
    Abstract base class for database backends.

    All methods are async to support async PostgreSQL.
    """

    # =========================================================================
    # LIFECYCLE
    # =========================================================================

    @abstractmethod
    async def init(self) -> None:
        """Initialize the database (create tables, run migrations)."""
        pass

    @abstractmethod
    async def close(self) -> None:
        """Close database connections."""
        pass

    @abstractmethod
    async def health_check(self) -> Dict[str, Any]:
        """Return health/status information."""
        pass

    # =========================================================================
    # IDENTITY OPERATIONS
    # =========================================================================

    @abstractmethod
    async def upsert_identity(
        self,
        agent_id: str,
        api_key_hash: str,
        parent_agent_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
        created_at: Optional[datetime] = None,
    ) -> int:
        """
        Create or update an identity.

        Returns: identity_id (primary key)
        """
        pass

    @abstractmethod
    async def get_identity(self, agent_id: str) -> Optional[IdentityRecord]:
        """Get identity by agent_id."""
        pass

    @abstractmethod
    async def get_identity_by_id(self, identity_id: int) -> Optional[IdentityRecord]:
        """Get identity by numeric identity_id."""
        pass

    @abstractmethod
    async def list_identities(
        self,
        status: Optional[str] = None,
        limit: int = 100,
        offset: int = 0,
        participated_only: bool = False,
    ) -> List[IdentityRecord]:
        """List identities with optional filtering.

        ``participated_only=True`` restricts to identities with at least one
        measured (``synthetic = false``) ``core.agent_state`` row. Default
        ``False`` preserves the show-everything behavior.
        """
        pass

    @abstractmethod
    async def list_recently_active_identities(
        self,
        cutoff: datetime,
        limit: int = 500,
    ) -> List[IdentityRecord]:
        """List active identities whose last_activity_at is after cutoff,
        ordered by last_activity_at DESC.

        Distinct from list_identities(status='active') in that the ordering
        + filter happen server-side on last_activity_at, so old-but-active
        substrate-anchored agents (Lumen and other long-lived residents)
        are not pushed off the result by a flood of newly-created
        ephemeral sessions. This is the query EventDetector seeding
        depends on — using list_identities's created_at DESC ordering
        re-fires `agent_new` for substrate agents on every restart once
        ephemeral session creation outpaces the seed limit.
        """
        pass

    @abstractmethod
    async def update_identity_status(
        self,
        agent_id: str,
        status: str,
        disabled_at: Optional[datetime] = None,
    ) -> bool:
        """Update identity status. Returns True if updated."""
        pass

    @abstractmethod
    async def update_identity_metadata(
        self,
        agent_id: str,
        metadata: Dict[str, Any],
        merge: bool = True,
    ) -> bool:
        """Update identity metadata. If merge=True, merges with existing."""
        pass

    @abstractmethod
    async def upsert_agent(
        self,
        agent_id: str,
        api_key: str,
        status: str = "active",
        purpose: Optional[str] = None,
        notes: Optional[str] = None,
        tags: Optional[List[str]] = None,
        parent_agent_id: Optional[str] = None,
        spawn_reason: Optional[str] = None,
        created_at: Optional[datetime] = None,
    ) -> bool:
        """
        Create or update an agent in core.agents table.
        
        This is required for foreign key references in dialectic_sessions.
        Returns True if successful.
        """
        pass

    @abstractmethod
    async def update_agent_fields(
        self,
        agent_id: str,
        *,
        status: Optional[str] = None,
        purpose: Optional[str] = None,
        notes: Optional[str] = None,
        tags: Optional[List[str]] = None,
        parent_agent_id: Optional[str] = None,
        spawn_reason: Optional[str] = None,
        label: Optional[str] = None,
        archived_at: Optional[datetime] = None,
    ) -> bool:
        """
        Update selected fields on core.agents WITHOUT touching api_key.

        Safer than upsert_agent() for routine metadata edits (purpose/notes/tags),
        because it avoids accidental overwrites of api_key or created_at.

        ``archived_at`` is written when provided so ``core.agents`` stays
        self-consistent (status='archived' ⟺ archived_at set) instead of
        leaving the timestamp only in audit.events.
        """
        pass

    @abstractmethod
    async def verify_api_key(self, agent_id: str, api_key: str) -> bool:
        """Verify API key for an identity."""
        pass

    @abstractmethod
    async def get_agent_label(self, agent_id: str) -> Optional[str]:
        """Get agent's display label."""
        pass

    @abstractmethod
    async def find_agent_by_label(self, label: str) -> Optional[str]:
        """Find agent UUID by label (for collision detection)."""
        pass

    # =========================================================================
    # SESSION OPERATIONS
    # =========================================================================

    @abstractmethod
    async def create_session(
        self,
        session_id: str,
        identity_id: int,
        expires_at: datetime,
        client_type: Optional[str] = None,
        client_info: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Create a new session. Returns True if created."""
        pass

    @abstractmethod
    async def get_session(self, session_id: str) -> Optional[SessionRecord]:
        """Get session by session_id."""
        pass

    @abstractmethod
    async def update_session_activity(self, session_id: str) -> bool:
        """Update session last_active timestamp. Returns True if updated."""
        pass

    @abstractmethod
    async def end_session(self, session_id: str) -> bool:
        """Mark session as inactive. Returns True if updated."""
        pass

    @abstractmethod
    async def get_active_sessions_for_identity(
        self,
        identity_id: int,
    ) -> List[SessionRecord]:
        """Get all active sessions for an identity."""
        pass

    @abstractmethod
    async def cleanup_expired_sessions(self) -> int:
        """Delete expired sessions. Returns count deleted."""
        pass

    # =========================================================================
    # AGENT STATE OPERATIONS
    # =========================================================================

    @abstractmethod
    async def record_agent_state(
        self,
        identity_id: int,
        entropy: float,
        integrity: float,
        void: float,
        regime: str,
        coherence: float,
        state_json: Optional[Dict[str, Any]] = None,
        risk_score: Optional[float] = None,
        epistemic_class: Optional[str] = None,
        checkpoint_id: Optional[str] = None,
    ) -> int:
        """Record a new state snapshot. Returns state_id."""
        pass

    @abstractmethod
    async def get_latest_agent_state(
        self,
        identity_id: int,
    ) -> Optional[AgentStateRecord]:
        """Get most recent state for an identity."""
        pass

    @abstractmethod
    async def get_agent_state_history(
        self,
        identity_id: int,
        limit: int = 100,
    ) -> List[AgentStateRecord]:
        """Get state history for an identity."""
        pass

    @abstractmethod
    async def get_all_latest_agent_states(self) -> List[AgentStateRecord]:
        """Get the most recent state for every agent (bulk dashboard query)."""
        pass

    async def get_latest_agent_list_summaries(
        self,
        agent_ids: Optional[Sequence[str]] = None,
    ) -> List[AgentStateRecord]:
        """Get lightweight latest-state summaries for agent list projections."""
        states = await self.get_all_latest_agent_states()
        if agent_ids is None:
            return states
        wanted = set(agent_ids)
        return [s for s in states if s.agent_id in wanted]

    # =========================================================================
    # AUDIT OPERATIONS
    # =========================================================================

    @abstractmethod
    async def append_audit_event(self, event: AuditEvent) -> bool:
        """Append an audit event. Returns True if inserted."""
        pass

    @abstractmethod
    async def query_audit_events(
        self,
        agent_id: Optional[str] = None,
        event_type: Optional[str] = None,
        event_types: Optional[List[str]] = None,
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None,
        limit: int = 1000,
        order: str = "asc",
        event_id: Optional[str] = None,
    ) -> List[AuditEvent]:
        """Query audit events with filtering, including an exact event ID."""
        pass

    @abstractmethod
    async def aggregate_audit_events(
        self,
        agent_id: Optional[str] = None,
        event_type: Optional[str] = None,
        event_types: Optional[List[str]] = None,
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None,
    ) -> List[Dict[str, Any]]:
        """Aggregate matching audit events over the whole window, with no LIMIT.

        One row per (agent_id, event_type) with count/first_ts/last_ts. Use this
        rather than summarising a LIMIT-ed page, which yields a total that is
        really a page size and a "last" timestamp that is really the oldest row.
        """
        pass

    @abstractmethod
    async def search_audit_events(
        self,
        query: str,
        agent_id: Optional[str] = None,
        limit: int = 200,
    ) -> List[AuditEvent]:
        """Full-text search on audit events."""
        pass

    # =========================================================================
    # CALIBRATION OPERATIONS
    # =========================================================================

    @abstractmethod
    async def get_calibration(self) -> Dict[str, Any]:
        """Get calibration data."""
        pass

    @abstractmethod
    async def update_calibration(self, data: Dict[str, Any]) -> bool:
        """Replace calibration at data['_version']; stale versions return False."""
        pass

    # =========================================================================
    # GRAPH OPERATIONS (AGE-specific)
    # =========================================================================

    async def graph_query(
        self,
        cypher: str,
        params: Optional[Dict[str, Any]] = None,
    ) -> List[Dict[str, Any]]:
        """
        Execute a Cypher query against the graph.

        Default implementation returns empty list (no graph support).
        PostgreSQL backend overrides with AGE implementation.
        """
        return []

    async def graph_available(self) -> bool:
        """Check if graph queries are available."""
        return False

    async def graph_status(self) -> str:
        """Classify graph availability: ``available``, ``absent`` or ``error``.

        Default derives it from ``graph_available()``: a backend without graph
        support reports ``absent``. The PostgreSQL backend overrides this to
        tell a missing AGE extension from a probe that failed.
        """
        return "available" if await self.graph_available() else "absent"

    # =========================================================================
    # TOOL USAGE OPERATIONS
    # =========================================================================

    @abstractmethod
    async def append_tool_usage(
        self,
        agent_id: Optional[str],
        session_id: Optional[str],
        tool_name: str,
        latency_ms: Optional[int],
        success: bool,
        error_type: Optional[str] = None,
        payload: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """Record tool usage. Returns True if inserted."""
        pass

    @abstractmethod
    async def query_tool_usage(
        self,
        agent_id: Optional[str] = None,
        tool_name: Optional[str] = None,
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None,
        limit: int = 1000,
    ) -> List[Dict[str, Any]]:
        """Query tool usage records."""
        pass
