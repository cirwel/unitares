"""
Lifecycle mutation handlers — write operations for agent metadata, archiving, and deletion.

Extracted from handlers.py for maintainability.
"""

import os
import uuid as _uuid
from typing import Dict, Any, Optional, Sequence, Tuple
from mcp.types import TextContent
from datetime import datetime, timezone

from src import agent_storage
from src.grounding.class_indicator import DEPRECATED_EMBODIED_ALIAS
from src.mcp_handlers.shared import lazy_mcp_server as mcp_server
from ..utils import (
    require_registered_agent,
    success_response,
    error_response,
)
from ..error_helpers import (
    agent_not_found_error,
    ownership_error,
)
from ..decorators import mcp_tool
from ..support.coerce import resolve_agent_uuid
from src.logging_utils import get_logger

from .helpers import _invalidate_agent_cache, require_owner_or_operator

logger = get_logger(__name__)

# Tags that grant capability rather than describe the agent. Server-granted
# only: the onboard classifier (grounding/onboard_classifier.py) and operator
# paths set these by calling agent_storage directly, bypassing this handler.
#
# A caller may KEEP the privileged tags it already carries -- `tags` is a
# whole-list replace, so rejecting them outright would de-privilege a resident
# that merely updated its notes -- but it may not add one it does not have.
#
# Each entry is load-bearing somewhere: 'admin' gates fleet-global
# set_thresholds (mcp_handlers/admin/config.py); 'embodied' alone satisfies R4
# dedicated_substrate (identity/substrate.py) and routes to tier 3;
# 'embodied'/'autonomous' short-circuit loop detection (agent_loop_detection.py)
# and the stuck sweep (lifecycle/stuck.py); 'persistent'/'protected'/'pioneer'
# confer auto-archival immunity (agent_lifecycle.py).
PRIVILEGED_TAGS = frozenset({
    "admin",
    "operator",
    "embodied",
    "persistent",
    "autonomous",
    "protected",
    "pioneer",
    # Deprecated alias of `embodied` (src/grounding/class_indicator.py); it
    # still exempts an agent from the stuck sweep and dialectic, so it may not
    # be self-assigned either.
    DEPRECATED_EMBODIED_ALIAS,
})


def _canonical_uuid(value: Any) -> Optional[str]:
    """``value`` as a canonical lowercase UUID string, or None if it is not one."""
    try:
        return str(_uuid.UUID(str(value)))
    except (ValueError, TypeError, AttributeError):
        return None


# Where a caller gets a target's UUID, for the refusals below. agent(action=
# 'list') alone is not an answer: it shows another agent's UUID only to an
# operator caller and gives anyone else a public handle for that row
# (lifecycle/query.py _visible_agent_identifier), which _require_named_target
# refuses. A caller's own row keeps its UUID.
_FINDING_THE_UUID = (
    "Your own UUID is the uuid start_session returned. agent(action='list') "
    "shows other agents' UUIDs only to operator callers (X-Unitares-Operator "
    "header); anyone else gets public handles there, which archive and delete "
    "refuse, so without operator credentials name your own UUID or one you "
    "were given."
)


def _require_named_target(
    arguments: Dict[str, Any], action: str,
) -> Tuple[Optional[str], Optional[TextContent]]:
    """The UUID a destructive action names in ``agent_id``, or a refusal.

    archive and delete act on another agent as readily as on the caller, so
    they never fall back to the caller's own identity: dispatch does not inject
    the session's id for them (middleware/params_step.py), and a call that
    names no target is refused here before anything resolves one. Until
    2026-09-27 agent(action='delete', confirm=true) with no agent_id deleted
    the caller, and describe_tool's lite view of both actions hid agent_id.

    Only a UUID names a target. A label is self-claimed, public_agent_id is
    shared by most identities that carry one (src/mcp_handlers/dialectic/
    auth.py), and require_registered_agent resolves either to the first
    cached holder, so delete(agent_id='<shared handle>') could delete an
    arbitrary agent. A metadata key is no better: legacy rows are keyed by
    their old non-UUID agent_id, which can equal another agent's handle.
    The UUID is returned canonical and written back to ``agent_id``; the
    handler then requires the resolved agent to be exactly it.
    """
    named = arguments.get("agent_id")
    if isinstance(named, str):
        named = named.strip()
    if not named:
        example = (
            "agent(action='delete', agent_id='<agent UUID>', confirm=true)"
            if action == "delete"
            else f"agent(action='{action}', agent_id='<agent UUID>')"
        )
        return None, error_response(
            f"agent(action='{action}') needs agent_id, the UUID of the agent to "
            f"{action}. It never defaults to your own agent.",
            error_code="TARGET_AGENT_REQUIRED",
            error_category="validation_error",
            details={
                "error_type": "target_agent_required",
                "action": action,
                "parameter": "agent_id",
            },
            recovery={
                "action": (
                    f"Pass agent_id: the UUID of the agent to {action}. "
                    + _FINDING_THE_UUID
                ),
                "related_tools": ["agent"],
                "example": example,
            },
        )
    canonical = _canonical_uuid(named)
    if canonical is None:
        return None, error_response(
            f"agent_id '{named}' is not an agent UUID, so nothing was "
            f"{_DONE[action]}. {action} takes the target's UUID: labels and "
            "public ids are shared by many agents and never select one to "
            "archive or delete.",
            error_code="TARGET_AGENT_UUID_REQUIRED",
            error_category="validation_error",
            details={
                "error_type": "target_agent_uuid_required",
                "action": action,
                "agent_id": str(named),
            },
            recovery={
                "action": "Pass the agent's UUID as agent_id. " + _FINDING_THE_UUID,
                "related_tools": ["agent"],
            },
        )
    arguments["agent_id"] = canonical
    return canonical, None


_DONE = {"archive": "archived", "delete": "deleted"}


def _target_not_found_error(named: str, action: str) -> TextContent:
    """The named UUID did not resolve to that agent.

    require_registered_agent resolves an id it cannot find to the session's
    bound agent, which is right for a caller naming itself and wrong for a
    target: archive(agent_id='<unknown UUID>') archived the caller.
    """
    return error_response(
        f"agent_id '{named}' names no registered agent, so nothing was "
        f"{_DONE[action]}. {action} never falls back to your own agent.",
        error_code="TARGET_AGENT_NOT_FOUND",
        error_category="validation_error",
        details={
            "error_type": "target_agent_not_found",
            "action": action,
            "agent_id": named,
        },
        recovery={
            "action": (
                "Pass the UUID of a registered agent as agent_id. "
                + _FINDING_THE_UUID
            ),
            "related_tools": ["agent"],
        },
    )


@mcp_tool("update_agent_metadata", timeout=10.0, register=False)
async def handle_update_agent_metadata(arguments: Dict[str, Any]) -> Sequence[TextContent]:
    """Update agent tags and notes

    SECURITY: Requires API key authentication and ownership verification.
    Agents can only update their own metadata.
    """
    # === KWARGS STRING UNWRAPPING ===
    if arguments and "kwargs" in arguments and isinstance(arguments["kwargs"], str):
        try:
            import json
            kwargs_parsed = json.loads(arguments["kwargs"])
            if isinstance(kwargs_parsed, dict):
                del arguments["kwargs"]
                arguments.update(kwargs_parsed)
        except (json.JSONDecodeError, TypeError):
            pass

    # Check write permission (bound=true required for writes)
    from ..identity.shared import require_write_permission
    allowed, write_error = require_write_permission(arguments=arguments)
    if not allowed:
        return [write_error]

    # SECURITY FIX: Require registered agent_id (prevents phantom agent_ids)
    agent_id, error = require_registered_agent(arguments)
    if error:
        return [error]

    # Wave 2 audit: force=True dropped per PR #350 precedent. Pre-mutation
    # existence check; in-memory cache is fresh enough.
    await mcp_server.load_metadata_async()

    if agent_id not in mcp_server.agent_metadata:
        return agent_not_found_error(agent_id)

    meta = mcp_server.agent_metadata[agent_id]

    # SECURITY: Verify ownership via session binding (UUID-based auth, Dec 2025)
    from ..utils import verify_agent_ownership
    from ..identity.shared import get_bound_agent_id
    if not verify_agent_ownership(agent_id, arguments):
        caller_id = get_bound_agent_id(arguments) or "unknown"
        return ownership_error(
            resource_type="agent_metadata",
            resource_id=agent_id,
            owner_agent_id=agent_id,
            caller_agent_id=caller_id,
        )

    # Stage edits off the live entry until validation and persistence succeed.
    changes: Dict[str, Any] = {}

    # Update status if provided (reactivation from archived)
    if "status" in arguments:
        new_status = arguments["status"]
        if new_status != "active":
            return [error_response(
                f"Only status='active' is supported (to reactivate archived agents). Got '{new_status}'.",
                error_code="INVALID_STATUS_TRANSITION",
            )]
        if getattr(meta, "status", None) != "archived":
            return [error_response(
                f"Agent is already '{getattr(meta, 'status', 'unknown')}', no status change needed.",
                error_code="INVALID_STATUS_TRANSITION",
            )]
        changes["status"] = "active"
        changes["archived_at"] = None

    # Update tags if provided
    if "tags" in arguments:
        requested_tags = arguments["tags"] or []
        held_tags = {str(t) for t in (getattr(meta, "tags", None) or [])}
        escalated = {
            str(t) for t in requested_tags
        } & PRIVILEGED_TAGS - held_tags
        if escalated:
            return [error_response(
                "Cannot self-assign privileged tags: "
                f"{', '.join(sorted(escalated))}.",
                recovery={
                    "action": (
                        "Privileged tags are server-granted. Resident tags are "
                        "assigned by the onboarding classifier; operator tags "
                        "require an operator path. Re-send tags without them "
                        "(tags you already hold are preserved)."
                    ),
                    "related_tools": ["agent", "identity"],
                    "note": (
                        "These tags gate capability (archival immunity, "
                        "loop-detection exemption, substrate trust tier, "
                        "threshold modification), not description."
                    ),
                },
            )]
        changes["tags"] = requested_tags

    # Update notes if provided
    if "notes" in arguments:
        append_notes = arguments.get("append_notes", False)
        if append_notes:
            timestamp = datetime.now(timezone.utc).isoformat()
            entry = f"[{timestamp}] {arguments['notes']}"
            changes["notes"] = f"{meta.notes}\n{entry}" if meta.notes else entry
        else:
            changes["notes"] = arguments["notes"]

    # Update purpose if provided
    if "purpose" in arguments:
        purpose = arguments.get("purpose")
        if purpose is None:
            # Allow explicit null to clear purpose
            changes["purpose"] = None
        elif isinstance(purpose, str):
            purpose_str = purpose.strip()
            changes["purpose"] = purpose_str if purpose_str else None

    # Update preferences if provided (v2.5.0+)
    if "preferences" in arguments:
        prefs = arguments.get("preferences")
        if prefs is None:
            changes["preferences"] = None
        elif isinstance(prefs, dict):
            # Validate verbosity if present
            if "verbosity" in prefs:
                valid_verbosity = {"minimal", "compact", "standard", "full", "auto"}
                if prefs["verbosity"] not in valid_verbosity:
                    return [error_response(
                        f"Invalid verbosity '{prefs['verbosity']}'. Valid options: {', '.join(valid_verbosity)}",
                        error_code="INVALID_PREFERENCE"
                    )]
            changes["preferences"] = prefs

    # PostgreSQL: Update metadata (single source of truth)
    try:
        saved = await agent_storage.update_agent(
            agent_id=agent_id,
            status=changes.get("status", getattr(meta, "status", None)),
            tags=changes.get("tags", meta.tags),
            notes=changes.get("notes", meta.notes),
            purpose=changes.get("purpose", getattr(meta, "purpose", None)),
            parent_agent_id=getattr(meta, "parent_agent_id", None),
            spawn_reason=getattr(meta, "spawn_reason", None),
        )
    except Exception as exc:
        logger.warning("PostgreSQL update_agent failed: %s", type(exc).__name__)
        saved = False

    if not saved:
        return [error_response(
            "Agent metadata update was not saved in full. Reload the agent before retrying.",
            error_code="METADATA_UPDATE_FAILED",
        )]

    for field, value in changes.items():
        setattr(meta, field, value)
    await _invalidate_agent_cache(agent_id)

    return success_response({
        "success": True,
        "message": "Agent metadata updated",
        "agent_id": agent_id,
        "tags": meta.tags,
        "notes": meta.notes,
        "purpose": getattr(meta, "purpose", None),
        "preferences": getattr(meta, "preferences", None),
        "updated_at": datetime.now(timezone.utc).isoformat()
    })

@mcp_tool("archive_agent", timeout=15.0, register=False)
async def handle_archive_agent(arguments: Dict[str, Any]) -> Sequence[TextContent]:
    """Archive an agent for long-term storage.

    Authorization: the agent itself, or a caller presenting a valid
    ``X-Unitares-Operator`` token (``require_owner_or_operator``). A bearer
    API key alone is not enough: every holder would be equally privileged.
    Mirrors handle_resume_agent pattern. The target is always named: see
    _require_named_target.
    """
    named, missing = _require_named_target(arguments, "archive")
    if missing:
        return [missing]

    # SECURITY FIX: Require registered agent_id (prevents phantom agent_ids)
    agent_id, error = require_registered_agent(arguments)
    if error:
        return [error]

    # Use authoritative UUID for internal lookups (agent_id might be a label)
    # require_registered_agent sets this after validating registration
    agent_uuid = resolve_agent_uuid(arguments, agent_id)

    # Wave 2 audit: force=True dropped per PR #350 precedent. Pre-mutation
    # existence check; in-memory cache is fresh enough.
    await mcp_server.load_metadata_async()

    if agent_uuid not in mcp_server.agent_metadata:
        return agent_not_found_error(agent_id)

    meta = mcp_server.agent_metadata[agent_uuid]

    if agent_uuid != named:
        return [_target_not_found_error(named, "archive")]

    denied = require_owner_or_operator(agent_uuid, arguments, action="archive", display_id=agent_id)
    if denied:
        return denied

    if meta.status == "archived":
        return [error_response(
            f"Agent '{agent_id}' is already archived",
            error_code="AGENT_ALREADY_ARCHIVED",
            error_category="validation_error",
            details={"error_type": "agent_already_archived", "agent_id": agent_id, "status": meta.status},
            recovery={
                "action": "Agent is already archived",
                "related_tools": ["agent"],
                "workflow": ["1. Check agent status with agent(action='get')", "2. Archived agents cannot be archived again"]
            }
        )]

    # Liveness guard: refuse to silently archive an agent that is plainly still
    # in use unless the caller opts in with force=true. A bulk "archive
    # everyone" pass (the 2026-06-14 council-agent incident) should not be able
    # to strand a running workflow without the operator confirming. Best-effort
    # and fail-open — if no liveness signal is found, archival proceeds.
    force = arguments.get("force", False)
    if isinstance(force, str):
        force = force.strip().lower() in ("true", "1", "yes")
    if not force:
        from .helpers import manual_archive_liveness_signals
        live_signals = await manual_archive_liveness_signals(agent_uuid, meta)
        if live_signals:
            return [error_response(
                f"Agent '{agent_id}' looks live or intentionally retained "
                f"({'; '.join(live_signals)}). Archiving it now may strand an "
                "active workflow. Pass force=true to archive anyway.",
                error_code="AGENT_LOOKS_LIVE",
                error_category="validation_error",
                details={"agent_id": agent_id, "liveness_signals": live_signals},
                recovery={
                    "action": "Confirm the agent is really idle, then re-issue with force=true",
                    "related_tools": ["observe", "agent"],
                    "workflow": [
                        "1. Check recent activity: observe(action='agent', target_agent_id='...')",
                        "2. If genuinely done, archive with force=true",
                    ],
                },
            )]

    reason = arguments.get("reason", "Manual archive")
    keep_in_memory = arguments.get("keep_in_memory", False)

    # Stamp notes with the sticky-archive marker so phases.py auto-resume
    # gate refuses to resurrect this identity on a later process_agent_update.
    # Must persist via update_agent() — an in-memory-only mutation would be
    # clobbered on the next load_metadata_async reload (P011). Orphan-sweep
    # archives go through a different code path and are intentionally NOT
    # stamped — they remain non-sticky so legitimate residents falsely
    # sweeped can recover after the cooldown window expires.
    existing_notes = (getattr(meta, "notes", "") or "").strip()
    if "user requested" not in existing_notes.lower():
        marker = f"user requested archive: {reason}"
        new_notes = f"{existing_notes}\n{marker}".strip() if existing_notes else marker
        try:
            await agent_storage.update_agent(agent_uuid, notes=new_notes)
            # Mirror in-memory ONLY on successful persist — otherwise the next
            # load_metadata_async reload would clobber a divergent meta.notes
            # and the marker would silently vanish (P011).
            meta.notes = new_notes
        except Exception as e:
            logger.warning(
                "Could not persist sticky-archive marker: %s. "
                "Cooldown window still protects against immediate resurrection.",
                type(e).__name__,
            )

    # Persist-first: write to Postgres before mutating in-memory state
    from .helpers import _archive_one_agent
    monitors = None if keep_in_memory else mcp_server.monitors
    ok = await _archive_one_agent(agent_uuid, meta, reason, monitors=monitors)
    if not ok:
        return [error_response(
            f"Failed to persist archival for '{agent_id}' — database write failed",
            error_code="ARCHIVE_PERSIST_FAILED",
        )]

    await _invalidate_agent_cache(agent_id)

    # Audit trail for archive operation
    try:
        from src.audit_log import audit_logger, AuditEntry
        from ..identity.shared import get_bound_agent_id
        caller_id = get_bound_agent_id(arguments) or "unknown"
        audit_logger._write_entry(AuditEntry(
            timestamp=datetime.now(timezone.utc).isoformat(),
            agent_id=agent_id,
            event_type="agent_archived",
            confidence=1.0,
            details={"reason": reason, "caller": caller_id, "keep_in_memory": keep_in_memory},
        ))
    except Exception:
        pass  # Audit logging is best-effort

    return success_response({
        "success": True,
        "message": f"Agent '{agent_id}' archived successfully",
        "agent_id": agent_id,
        "lifecycle_status": "archived",
        "archived_at": meta.archived_at,
        "reason": reason,
        "kept_in_memory": keep_in_memory
    })


_BACKUP_NAME_ATTEMPTS = 100


def _write_private_backup_sync(backup_dir, stem: str, backup_data: dict):
    """Write backup_data as JSON to a new file only the server's user can read.

    The archive directory is created 0700 when this creates it; an existing
    one keeps the mode its operator gave it. The file is always new
    (O_CREAT|O_EXCL, so nothing is written through an existing file or a
    planted link) and is created 0600, then set to exactly 0600 on the open
    descriptor in case the umask narrowed it further. A second backup of the
    same agent within the same second gets a numbered name instead of
    replacing the first. A write that fails removes its partial file, so the
    caller's backup_path=None is accurate. Returns the path written.
    """
    import json

    def _discard(path) -> None:
        try:
            os.unlink(path)
        except OSError:
            pass

    os.makedirs(backup_dir, mode=0o700, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    for attempt in range(_BACKUP_NAME_ATTEMPTS):
        path = backup_dir / (f"{stem}.json" if attempt == 0 else f"{stem}_{attempt}.json")
        try:
            fd = os.open(path, flags, 0o600)
        except FileExistsError:
            continue
        try:
            os.fchmod(fd, 0o600)
            f = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            os.close(fd)
            _discard(path)
            raise
        try:
            with f:
                json.dump(backup_data, f, indent=2)
                f.flush()
                os.fsync(f.fileno())
        except BaseException:
            _discard(path)
            raise
        return path
    raise FileExistsError(f"no free backup name for {stem}")


@mcp_tool("delete_agent", timeout=15.0, register=False)
async def handle_delete_agent(arguments: Dict[str, Any]) -> Sequence[TextContent]:
    """Delete agent and archive data (protected: cannot delete pioneer agents).

    Authorization: the agent itself, or a caller presenting a valid
    ``X-Unitares-Operator`` token (``require_owner_or_operator``).
    Still requires confirm=true and pioneer protection. The target is always
    named: see _require_named_target.
    """
    named, missing = _require_named_target(arguments, "delete")
    if missing:
        return [missing]

    # SECURITY FIX: Require registered agent_id (prevents phantom agent_ids)
    agent_id, error = require_registered_agent(arguments)
    if error:
        return [error]

    confirm = arguments.get("confirm", False)
    if not confirm:
        return [error_response("Deletion requires explicit confirmation (confirm=true)")]

    # Use authoritative UUID for internal lookups
    agent_uuid = resolve_agent_uuid(arguments, agent_id)

    # Wave 2 audit: force=True dropped per PR #350 precedent. Pre-mutation
    # existence check; in-memory cache is fresh enough.
    await mcp_server.load_metadata_async()

    if agent_uuid not in mcp_server.agent_metadata:
        return agent_not_found_error(agent_id)

    meta = mcp_server.agent_metadata[agent_uuid]

    if agent_uuid != named:
        return [_target_not_found_error(named, "delete")]

    denied = require_owner_or_operator(agent_uuid, arguments, action="delete", display_id=agent_id)
    if denied:
        return denied

    # Check if agent is a pioneer (protected)
    if "pioneer" in meta.tags:
        return [error_response(
            f"Cannot delete pioneer agent '{agent_id}'",
            recovery={
                "action": "Pioneer agents are protected from deletion. Use agent(action='archive') instead.",
                "related_tools": ["agent"],
                "workflow": ["1. Call agent(action='archive') to archive instead of delete", "2. Pioneer agents preserve system history"]
            }
        )]

    backup_first = arguments.get("backup_first", True)

    # Backup if requested
    backup_path = None
    if backup_first:
        try:
            import asyncio
            from pathlib import Path
            from src.agent_metadata_redaction import redacted_metadata
            backup_dir = Path(mcp_server.project_root) / "data" / "archives"
            backup_stem = f"{agent_id}_backup_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}"
            # The credential-free view, never the whole to_dict(), which
            # carries the agent's api_key and bound session key. The delete
            # is a soft delete: the identity row, api_key included, stays in
            # PostgreSQL, so this file is an audit copy, not the restore path.
            backup_data = {
                "agent_id": agent_id,
                "metadata": redacted_metadata(meta),
                "backed_up_at": datetime.now(timezone.utc).isoformat()
            }

            # Write backup file in executor to avoid blocking event loop
            loop = asyncio.get_running_loop()
            backup_path = str(await loop.run_in_executor(
                None, _write_private_backup_sync, backup_dir, backup_stem, backup_data,
            ))
        except Exception as e:
            logger.warning(f"Could not backup agent before deletion: {e}")

    # Persist-first: PostgreSQL is the source of truth, so a failed delete must
    # leave in-memory state untouched and report the failure, as archive does.
    try:
        if not await agent_storage.delete_agent(agent_id):
            raise RuntimeError("Database did not confirm deletion")
        logger.debug("PostgreSQL: Deleted agent")
    except Exception as e:
        logger.warning(f"PostgreSQL delete_agent failed: {e}", exc_info=True)
        return [error_response(
            f"Failed to persist deletion for '{agent_id}' — database write failed",
            error_code="DELETE_PERSIST_FAILED",
        )]

    meta.status = "deleted"
    meta.add_lifecycle_event("deleted", "Manual deletion")

    # Remove from monitors
    if agent_id in mcp_server.monitors:
        del mcp_server.monitors[agent_id]

    await _invalidate_agent_cache(agent_id)

    # Audit trail for delete operation
    try:
        from src.audit_log import audit_logger, AuditEntry
        from ..identity.shared import get_bound_agent_id
        caller_id = get_bound_agent_id(arguments) or "unknown"
        audit_logger._write_entry(AuditEntry(
            timestamp=datetime.now(timezone.utc).isoformat(),
            agent_id=agent_id,
            event_type="agent_deleted",
            confidence=1.0,
            details={"caller": caller_id, "backup_path": backup_path},
        ))
    except Exception:
        pass  # Audit logging is best-effort

    return success_response({
        "success": True,
        "message": f"Agent '{agent_id}' deleted successfully",
        "agent_id": agent_id,
        "archived": backup_path is not None,
        "backup_path": backup_path
    })


@mcp_tool("release_agent_presence", timeout=10.0, register=False)
async def handle_release_presence(arguments: Dict[str, Any]) -> Sequence[TextContent]:
    """Release the caller's own presence lease on a clean exit.

    Scoped to the bound identity only: there is no agent_id to target, so one
    agent cannot mark another as exited. A host's session-end hook calls this so
    a successor can declare this agent as its parent right away instead of
    waiting out the lease TTL. A crash never reaches here, and the TTL remains
    the backstop.
    """
    from ..identity.shared import require_write_permission, get_bound_agent_id
    allowed, write_error = require_write_permission(arguments=arguments)
    if not allowed:
        return [write_error]

    agent_uuid = get_bound_agent_id(arguments=arguments)
    if not agent_uuid:
        return [error_response(
            "release_presence needs a bound session: pass the client_session_id "
            "from start_session.",
            error_code="IDENTITY_REQUIRED",
        )]

    # The releasing session's own id, in both the context and argument forms,
    # so its late final check-in cannot re-acquire what it just released.
    from ..context import get_context_client_session_id
    session_ids = tuple(
        {str(s) for s in (get_context_client_session_id(), arguments.get("client_session_id")) if s}
    )

    from ..identity.agent_presence_lease import release_agent_presence
    result = await release_agent_presence(agent_uuid, session_ids)

    # A process binding also reads as a live parent, for five minutes after its
    # last onboard, so retire this session's bindings too. Only when this
    # session was the last holder: never while another session keeps presence.
    bindings_retired: int | None = 0
    if result["released"] or result["reason"] in {"no_live_lease", "lease_plane_unavailable"}:
        from ..identity.agent_presence_lease import mark_bindings_retired
        from ..identity.process_binding import retire_bindings
        # Before retiring, so an insert still in flight retires its own row.
        mark_bindings_retired(agent_uuid)
        bindings_retired = await retire_bindings(agent_uuid)
        if bindings_retired is None:
            bindings_retired = await retire_bindings(agent_uuid)  # one retry

    response = {
        "action": "release_presence",
        "agent_id": agent_uuid,
        "released": result["released"],
        "reason": result["reason"],
        "bindings_retired": bindings_retired,
    }
    if result.get("retryable"):
        # A transient failure (lease_lookup_failed, release_unavailable): a
        # lease may still be live, so no binding was retired; repeat the call.
        response["retryable"] = True
    if bindings_retired is None:
        # A live binding may remain, and it still reads as a running parent
        # for up to five minutes; say so rather than report a clean exit.
        response["binding_retirement_failed"] = True
    return success_response(response)
