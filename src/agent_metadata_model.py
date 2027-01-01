"""
Agent metadata model and shared state.

Contains AgentMetadata dataclass, the in-memory agent registry (agent_metadata dict),
and project-level constants shared across agent_state sub-modules.
"""

from __future__ import annotations

import re
import sys
import threading
from pathlib import Path
from dataclasses import dataclass, asdict
from datetime import datetime, timezone

# -----------------------------------------------------------------------------
# BOOTSTRAP IMPORT PATH (critical for Claude Desktop / script execution)
# -----------------------------------------------------------------------------
_PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

# Load .env file if present
try:
    from dotenv import load_dotenv
    _env_path = _PROJECT_ROOT / ".env"
    if _env_path.exists():
        load_dotenv(_env_path)
except ImportError:
    pass

from src.logging_utils import get_logger
logger = get_logger(__name__)



_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I
)


def _joinable_audit_agent_id(agent_id: str | None) -> tuple[str | None, str | None]:
    """Split a lifecycle agent_id into (joinable key, unjoinable handle).

    `audit.events.agent_id` was being written with whatever this metadata object
    happened to carry, and that is two different identifier spaces. Measured
    2026-08-12: of 12 `lifecycle_paused` rows in eleven days, 5 held a UUID and
    7 held a structured handle like `Gpt_5_20260810`. `core.identities.agent_id`
    holds UUIDs; the handle is a presentation construct returned by onboard. It
    is stored as `public_agent_id` (identity metadata, `core.session_bindings`),
    but it is not unique: on 2026-09-24, 8 of the 11 distinct handles on these
    rows were shared by 2 to 37 identities each, so a join on it can attribute
    a row to the wrong agent or to several.

    Those rows are still attributable, through the `circuit_breaker_trip` event
    the pause path in `agent_loop_detection` broadcasts with the UUID. Pauses
    carry an `actuation_id` in both events, so join on that key. Rows written
    before actuation provenance was deployed (2026-08-12) have no
    `actuation_id`; for those, fall back to the trip event within a second of
    the lifecycle row. On 2026-09-24 every handle-only `lifecycle_paused` row
    since 2026-08-06 resolved to exactly one identity this way (5 by key, 9 by
    time). The time fallback can mis-attribute two pauses in the same second.

    The trip event itself only exists from 2026-04-16. The 55 non-UUID
    `lifecycle_paused` rows before that (2026-04-09 to 04-11, all carrying the
    task name `eisv-sync-task`) have no trip event and match neither join;
    those are genuinely unattributable. Every non-UUID row after it, 23 of them
    from 2026-05-30 through 2026-09-21, matched exactly one trip event.

    Worse than obscuring the attribution is what the handle does to readers. In
    the `audit.events.agent_id` column, such a row is the ONLY row that
    identifier ever produces, so "the paused agent went
    silent afterwards" is true of the schema and says nothing about the agent. A
    pause-compliance conclusion was drawn from exactly that and was wrong.

    So: emit the UUID when there is one, otherwise NULL plus the handle in the
    payload. This follows the rule already stated for the tool-usage recorder —
    "a UUID clamp alone would only make a forged value JOINABLE, which is worse
    than NULL". An honestly unattributed event tells its reader to do the
    recovery join above; a plausible-looking key invites a direct join that
    matches no UUID, or through the handle matches the wrong agent or several.
    """
    candidate = (agent_id or "").strip()
    if _UUID_RE.match(candidate):
        return candidate, None
    # Whitespace is absence, not a handle worth carrying.
    return None, (candidate or None)


def _emit_lifecycle_event(
    agent_id: str,
    event: str,
    reason: str | None,
    timestamp: str,
    label: str = "",
    actuation_id: str | None = None,
):
    """Broadcast a lifecycle event via the event bus. Fire-and-forget."""
    try:
        import asyncio
        from src.broadcaster import broadcaster_instance

        # Both write paths below share one clamp, so neither can reintroduce an
        # unjoinable key. See _joinable_audit_agent_id.
        audit_agent_id, unjoinable_handle = _joinable_audit_agent_id(agent_id)

        # Test-agent lifecycle is housekeeping, not governance-relevant.
        # Still audit, but don't broadcast (avoids flooding Discord).
        _reason = reason or ""
        _label = label.lower()
        _is_test = (
            _label.startswith("cli-pytest")
            or _label.startswith("test_")
            or _label.startswith("test-")
            or _label.startswith("itest-")
            or _label.startswith("itest_")
            or _label.startswith("demo_")
            or "pytest" in _label
        )
        skip_broadcast = (
            _is_test
            or (event == "archived"
                and ("Auto-archived" in _reason or "Orphan cleanup" in _reason))
        )

        async def _emit():
            # Exactly one audit row per lifecycle transition.
            # broadcast_event triggers _persist_event which writes to audit.events;
            # fall back to a direct write only when broadcast is skipped or fails.
            broadcast_persisted = False
            if not skip_broadcast:
                try:
                    await broadcaster_instance.broadcast_event(
                        event_type=f"lifecycle_{event}",
                        agent_id=audit_agent_id,
                        payload={
                            "reason": reason,
                            "event": event,
                            **(
                                {"agent_handle": unjoinable_handle}
                                if unjoinable_handle else {}
                            ),
                            **(
                                {"actuation_id": actuation_id}
                                if actuation_id is not None else {}
                            ),
                        },
                    )
                    broadcast_persisted = True
                except Exception as e:
                    logger.debug(f"Lifecycle broadcast failed: {e}")

            if not broadcast_persisted:
                try:
                    from src.audit_db import append_audit_event_async
                    await append_audit_event_async({
                        "timestamp": timestamp,
                        "event_type": f"lifecycle_{event}",
                        "agent_id": audit_agent_id,
                        "details": {
                            "reason": reason,
                            "event": event,
                            **(
                                {"agent_handle": unjoinable_handle}
                                if unjoinable_handle else {}
                            ),
                            **(
                                {"actuation_id": actuation_id}
                                if actuation_id is not None else {}
                            ),
                        },
                    })
                except Exception as e:
                    logger.debug(f"Lifecycle audit write failed: {e}")

        # Schedule onto the running event loop if available
        try:
            asyncio.get_running_loop()  # raises RuntimeError if no loop
            from src.background_tasks import create_tracked_task
            create_tracked_task(_emit(), name="lifecycle_broadcast")
        except RuntimeError:
            pass  # No event loop — skip broadcast (e.g. during tests)
    except Exception:
        pass  # Never let broadcasting break lifecycle transitions

# Project root (single source of truth for file locations)
project_root = _PROJECT_ROOT

# MCP types used for error responses in auth functions
try:
    from mcp.types import TextContent
except ImportError:
    class TextContent:
        def __init__(self, type: str = "text", text: str = ""):
            self.type = type
            self.text = text

# Server version + build date + commit sha - derived at startup, never hand-maintained
from src.versioning import (
    load_build_date_from_repo,
    load_build_sha_from_repo,
    load_version_from_file,
)

def _load_version():
    """Load version from VERSION file (single source of truth)."""
    return load_version_from_file(project_root)

SERVER_VERSION = _load_version()
SERVER_BUILD_DATE = load_build_date_from_repo(project_root)
SERVER_BUILD_SHA = load_build_sha_from_repo(project_root)


def _normalize_http_proxy_base(url: str) -> str:
    """Normalize HTTP proxy base URL to a plain base (no trailing /v1/tools(/call))."""
    u = (url or "").strip()
    if not u:
        return u
    u = u.rstrip("/")
    if u.endswith("/v1/tools/call"):
        return u[: -len("/v1/tools/call")]
    if u.endswith("/v1/tools"):
        return u[: -len("/v1/tools")]
    return u


@dataclass
class AgentMetadata:
    """Agent lifecycle metadata"""
    agent_id: str
    status: str  # "active", "waiting_input", "paused", "archived", "deleted"
    created_at: str  # ISO format
    last_update: str  # ISO format
    version: str = "v1.0"
    total_updates: int = 0
    tags: list[str] = None
    notes: str = ""
    lifecycle_events: list[dict] = None
    paused_at: str = None
    archived_at: str = None
    parent_agent_id: str = None
    spawn_reason: str = None
    api_key: str = None
    # core.identities.api_key_hash, loaded so ownership survives a reload:
    # the registry never returns the plaintext key (agent_storage).
    api_key_hash: str = None
    recent_update_timestamps: list[str] = None
    recent_decisions: list[str] = None
    loop_detected_at: str = None
    loop_cooldown_until: str = None
    recovery_attempt_at: str = None
    last_response_at: str = None
    response_completed: bool = False
    health_status: str = "unknown"
    dialectic_conditions: list[dict] = None
    active_session_key: str = None
    session_bound_at: str = None
    thread_id: str = None
    node_index: int = 1
    purpose: str = None
    agent_uuid: str = None
    public_agent_id: str = None
    structured_id: str = None
    label: str = None
    # The display label the server assigned: at mint ([AUTO_NAME]), written
    # once to core.identities.metadata and never updated, or the Agent_<uuid8>
    # name a knowledge write gives an agent with no meaningful label (in
    # memory only, where that name is set). label_source reads "auto" while
    # the name it reads (display_name, else label) still equals this value.
    # A claim through set_agent_label (identity(client_session_id=...,
    # name=...)) clears that in-memory display_name
    # (identity/persistence.drop_stale_display_name), so the claimed label is
    # displayed and reads "claimed". None for
    # agents minted on a server that did not yet run this change (#2478) and
    # for lazily persisted mints.
    auto_label: str = None
    preferences: dict = None

    def __post_init__(self):
        if self.tags is None:
            self.tags = []
        if self.lifecycle_events is None:
            self.lifecycle_events = []
        if self.recent_update_timestamps is None:
            self.recent_update_timestamps = []
        if self.recent_decisions is None:
            self.recent_decisions = []
        if self.dialectic_conditions is None:
            self.dialectic_conditions = []

    def to_dict(self) -> dict:
        """Convert to dictionary for JSON serialization"""
        return asdict(self)

    MAX_LIFECYCLE_EVENTS = 50
    MAX_RECENT_UPDATES = 10

    def add_lifecycle_event(
        self,
        event: str,
        reason: str = None,
        *,
        actuation_id: str | None = None,
        timestamp: str | None = None,
        pause_token: str | None = None,
        detector_reset: bool = False,
    ):
        """Use the committed event timestamp when publishing a durable transition."""
        ts = timestamp or datetime.now(timezone.utc).isoformat()
        entry = {
            "event": event,
            "timestamp": ts,
            "reason": reason
        }
        if actuation_id is not None:
            entry["actuation_id"] = actuation_id
        if pause_token is not None:
            entry["pause_token"] = pause_token
        if detector_reset:
            entry["detector_reset"] = True
        self.lifecycle_events.append(entry)
        if len(self.lifecycle_events) > self.MAX_LIFECYCLE_EVENTS:
            self.lifecycle_events = self.lifecycle_events[-self.MAX_LIFECYCLE_EVENTS:]
        # Fire-and-forget broadcast + audit for sentinel consumption
        label = getattr(self, "label", None) or ""
        _emit_lifecycle_event(
            self.agent_id,
            event,
            reason,
            ts,
            label=label,
            actuation_id=actuation_id,
        )

    def add_recent_update(self, timestamp: str, decision: str) -> None:
        """Append to recent_update_timestamps and recent_decisions with bounded cap.

        Loop detection reads these as parallel arrays. Using this method
        guarantees the MAX_RECENT_UPDATES cap so a new caller can't
        accidentally grow the lists unboundedly (Watcher P002).
        """
        self.recent_update_timestamps.append(timestamp)
        self.recent_decisions.append(decision)
        cap = self.MAX_RECENT_UPDATES
        if len(self.recent_update_timestamps) > cap:
            self.recent_update_timestamps = self.recent_update_timestamps[-cap:]
            self.recent_decisions = self.recent_decisions[-cap:]

    def validate_consistency(self) -> tuple[bool, list[str]]:
        """
        Validate metadata consistency invariants.

        Returns:
            (is_valid, list_of_errors)
        """
        errors = []

        timestamps_len = len(self.recent_update_timestamps)
        decisions_len = len(self.recent_decisions)

        if timestamps_len != decisions_len:
            errors.append(
                f"recent_update_timestamps ({timestamps_len} entries) and "
                f"recent_decisions ({decisions_len} entries) have mismatched lengths"
            )

        if self.total_updates <= 10:
            if timestamps_len != self.total_updates:
                errors.append(
                    f"total_updates ({self.total_updates}) does not match "
                    f"recent_update_timestamps length ({timestamps_len})"
                )
        else:
            if timestamps_len > 10:
                errors.append(
                    f"recent_update_timestamps ({timestamps_len} entries) exceeds cap of 10"
                )
            if decisions_len > 10:
                errors.append(
                    f"recent_decisions ({decisions_len} entries) exceeds cap of 10"
                )

        if self.status == "paused" and not self.paused_at:
            errors.append("status is 'paused' but paused_at is None")

        try:
            if self.created_at:
                datetime.fromisoformat(self.created_at.replace('Z', '+00:00') if 'Z' in self.created_at else self.created_at)
            if self.last_update:
                datetime.fromisoformat(self.last_update.replace('Z', '+00:00') if 'Z' in self.last_update else self.last_update)
            if self.paused_at:
                datetime.fromisoformat(self.paused_at.replace('Z', '+00:00') if 'Z' in self.paused_at else self.paused_at)
            if self.archived_at:
                datetime.fromisoformat(self.archived_at.replace('Z', '+00:00') if 'Z' in self.archived_at else self.archived_at)
        except (ValueError, AttributeError) as e:
            errors.append(f"Invalid timestamp format: {e}")

        return len(errors) == 0, errors


# Store agent metadata (shared mutable dict — all sub-modules use this reference)
agent_metadata: dict[str, AgentMetadata] = {}

# Lazy loading state (for fast server startup)
_metadata_loading_lock = threading.Lock()
_metadata_loading = False
_metadata_loaded = False
_metadata_loaded_event = threading.Event()

# Metadata cache state
_metadata_cache_state = {
    "last_load_time": 0.0,
    "last_file_mtime": 0.0,
    "cache_ttl": 60.0,
    "dirty": False
}

# Shorter TTL for exploration tools (list_agents, check_continuity_health) so agents
# first exploring the system get fresh agent/system info instead of stale cache.
EXPLORATION_CACHE_TTL = 15.0

# Batched metadata save state
_metadata_batch_state = {
    "dirty": False,
    "save_task": None,
    "save_lock": None,
    "debounce_delay": 0.5,
    "max_batch_delay": 2.0,
    "last_save_time": 0,
    "pending_save": False
}
