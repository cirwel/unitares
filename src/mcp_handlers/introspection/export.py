"""
Export tool handlers.
"""

from typing import Dict, Any, Sequence
from mcp.types import TextContent
import os
import re
import stat
import json
from datetime import datetime
from ..utils import success_response, error_response, require_registered_agent
from ..decorators import mcp_tool
from src.governance_glossary import get_eisv_glossary
from src.logging_utils import get_logger
from src.mcp_handlers.shared import lazy_mcp_server as mcp_server
from src.report_excerpt import scrub_credentials

logger = get_logger(__name__)

_EXPORT_FORMATS = ("json", "csv")
# Newest rows per record family (checkpoints, findings, outcomes) in a
# complete package; each family reports `truncated` when more exist.
_RECORD_LIMIT = 1000
# A bare file stem: no separators, no leading dot, so it cannot name a path
# outside the export directory (an absolute value makes os.path.join drop the
# base, and ".." walks out of it).
_EXPORT_STEM = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


def _invalid_export_stem(custom_filename: Any) -> bool:
    return (
        not isinstance(custom_filename, str)
        or _EXPORT_STEM.fullmatch(custom_filename) is None
        or ".." in custom_filename
    )


_FINDING_FIELDS = (
    "id", "type", "summary", "details", "tags", "severity", "status",
    "response_to_id", "response_type", "closure_class", "closure_standard",
    "closure_evidence", "verification_stale", "verification_state",
    "superseded_by", "replacement_state", "active_replacements",
    "contested_replacements", "direct_replacements",
    "corrected_by", "active_corrections", "contested_corrections",
    "correction_target_state", "annotations_incomplete",
    "created_at", "updated_at", "resolved_at",
)
_EISV_OUTCOME_KEYS = (
    "eisv_e", "eisv_i", "eisv_s", "eisv_v", "eisv_phi",
    "eisv_verdict", "eisv_coherence", "eisv_regime",
)

# The complete package's metadata layer is a file on the server's disk that
# outlives the session that asked for it, so it is built from an allowlist:
# a metadata field reaches the file only when it is named below. A field added
# to AgentMetadata later stays out until someone decides it belongs here.
#
# Left out on purpose:
#   api_key            the agent's ownership secret, compared in
#                      agent_identity_auth.verify_agent_ownership.
#   active_session_key the bound session id. A keyed id
#                      (agent-{uuid12}-{tag}) is a bearer credential; it is
#                      exported only as its audit reference (below).
#   preferences        an arbitrary caller-supplied dict; only its
#                      "verbosity" key, the one the server reads, is kept.
#
# Copied as stored. None of these authenticates a caller:
_METADATA_PLAIN_FIELDS = (
    # The public UUID the package is about, and the display handles other
    # read surfaces (observe, agent list) already show.
    "agent_id", "agent_uuid", "public_agent_id", "structured_id",
    "label", "auto_label",
    # Lifecycle state and its timestamps.
    "status", "version", "created_at", "last_update", "paused_at",
    "archived_at", "session_bound_at", "loop_detected_at",
    "loop_cooldown_until", "recovery_attempt_at", "last_response_at",
    "response_completed", "health_status", "tags",
    # Check-in bookkeeping, which the package's validation block compares
    # with the EISV history: counts, timestamps and decision names.
    "total_updates", "recent_update_timestamps", "recent_decisions",
    # Declared lineage. thread_id is a grouping key (a "t-" digest or a
    # thread name the client chose), not something identity resolution
    # accepts as proof.
    "parent_agent_id", "spawn_reason", "thread_id", "node_index",
)
# Free text an agent or operator wrote, which could quote a secret: copied
# through scrub_credentials, which is best effort, not a guarantee.
_METADATA_TEXT_FIELDS = ("notes", "purpose")
# Keys a lifecycle event is written with (AgentMetadata.add_lifecycle_event,
# the durable pause and resume writers, pause expiry). Only reason is free
# text; pause_token is the paused_at timestamp.
_LIFECYCLE_EVENT_KEYS = ("event", "timestamp", "reason", "actuation_id", "pause_token")
_PREFERENCE_KEYS = ("verbosity",)

# Every string in the metadata layer, free text or not, also loses two kinds
# of credential that scrub_credentials has no pattern for:
#   - a keyed session id anywhere in the text (the shape stable_session._KEYED
#     accepts, unanchored). Agents are told to keep their client_session_id
#     across compaction, so it can turn up in notes, purposes and summaries.
#     It becomes its audit reference, which still correlates with audit.events.
#   - the agent's own api_key and bound session key, matched exactly, since
#     the export holds both values. Shorter values are not searched for:
#     replacing them could rewrite unrelated text such as timestamps, and the
#     server issues no credential that short.
_KEYED_SESSION_IN_TEXT = re.compile(r"agent-[0-9a-f]{8}-[0-9a-f]{3}-[a-z2-7]{20}")
_MIN_OWN_SECRET_LEN = 8
_REDACTED = "[REDACTED]"


def _clean(value: Any, own_secrets: tuple[str, ...], *, free_text: bool = False) -> Any:
    """Copy of value with credentials removed from every string in it.

    Keyed ids are replaced before the exact values: a legacy session key
    (agent-{uuid12}) is a prefix of the same agent's keyed id, and replacing
    it first would leave the keyed id's tag behind. The deterministic
    replacements also run before scrub_credentials, so a partial scrub cannot
    break up a value they would have matched.
    """
    if isinstance(value, str):
        text = _KEYED_SESSION_IN_TEXT.sub(
            lambda m: _session_reference(m.group(0)) or _REDACTED, value,
        )
        for secret in own_secrets:
            text = text.replace(secret, _REDACTED)
        return scrub_credentials(text) if free_text else text
    if isinstance(value, dict):
        return {k: _clean(v, own_secrets, free_text=free_text) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v, own_secrets, free_text=free_text) for v in value]
    return value


def _session_reference(session_key: Any) -> str | None:
    """The audit reference of a keyed session id, else None.

    audit_reference turns a keyed id into "csid:" plus a sha256 prefix, the
    same value audit.events holds, so the export still correlates with the
    audit record. It returns other session keys unchanged, and those can be
    a transport session id or a client address fingerprint, so the export
    carries no reference for them.
    """
    from src.mcp_handlers.identity.stable_session import audit_reference, classify

    if not isinstance(session_key, str) or classify(session_key) != "keyed":
        return None
    return audit_reference(session_key)


def _exportable_metadata(meta: Any) -> dict:
    """The allowlisted view of an agent's metadata that an export file holds."""
    if meta is None:
        return {}
    raw = meta.to_dict()
    own = tuple(
        s for s in (raw.get("api_key"), raw.get("active_session_key"))
        if isinstance(s, str) and len(s) >= _MIN_OWN_SECRET_LEN
    )
    out = {k: _clean(raw[k], own) for k in _METADATA_PLAIN_FIELDS if k in raw}
    for key in _METADATA_TEXT_FIELDS:
        if key in raw:
            out[key] = _clean(raw[key], own, free_text=True)
    if "lifecycle_events" in raw:
        out["lifecycle_events"] = [
            {
                k: _clean(event[k], own, free_text=(k == "reason"))
                for k in _LIFECYCLE_EVENT_KEYS if k in event
            }
            for event in (raw["lifecycle_events"] or [])
            if isinstance(event, dict)
        ]
    if "dialectic_conditions" in raw:
        # Structured entries the dialectic resolver writes; the original
        # condition text inside them is free text.
        out["dialectic_conditions"] = _clean(raw["dialectic_conditions"] or [], own, free_text=True)
    if "preferences" in raw:
        prefs = raw["preferences"] if isinstance(raw["preferences"], dict) else {}
        out["preferences"] = {k: _clean(prefs[k], own) for k in _PREFERENCE_KEYS if k in prefs}
    if "active_session_key" in raw:
        out["active_session_ref"] = _session_reference(raw["active_session_key"])
    return out


def _plain(key: str, value: Any) -> Any:
    """JSON-ready value: timestamps as ISO text, jsonb text decoded."""
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if key in ("provenance", "detail") and isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _family(rows: list, limit: int, fields: tuple | None = None) -> dict:
    """Newest `limit` rows; `truncated` when the read returned one more."""
    items = [
        {k: _plain(k, v) for k, v in dict(r).items() if fields is None or k in fields}
        for r in rows[:limit]
    ]
    return {"items": items, "returned": len(items), "truncated": len(rows) > limit}


async def _attach_replacements(items: list, graph: Any = None) -> None:
    """Annotate exported findings with ``superseded_by``, ``corrected_by``, and closure/verification metadata."""
    import inspect
    from src.knowledge_graph import is_verification_stale

    closing_statuses = {"resolved", "closed", "wont_fix", "superseded"}
    for item in items:
        if item.get("closure_class") is None and (
            item.get("status") in closing_statuses
            or (item.get("status") in {"archived", "cold"} and bool(item.get("resolved_at")))
        ):
            item["closure_standard"] = "undeclared"
        if is_verification_stale(
            item.get("summary"),
            item.get("details"),
            item.get("closure_class"),
            item.get("closure_evidence"),
            item.get("provenance") if isinstance(item.get("provenance"), dict) else None,
        ):
            item["verification_stale"] = True
            item["verification_state"] = "claim_modified_after_verification"

    superseded = [i for i in items if i.get("status") == "superseded" and i.get("id")]
    non_superseded = [i for i in items if i.get("status") != "superseded" and i.get("id")]
    if not superseded and not non_superseded:
        return
    replacements: dict = {}
    rich_sup_info: dict = {}
    corrections: dict = {}
    rich_corr_info: dict = {}
    sup_failed = False
    corr_failed = False
    try:
        if graph is None:
            from src.knowledge_graph import get_knowledge_graph
            graph = await get_knowledge_graph()
    except Exception as e:  # noqa: BLE001 — the link is best-effort in an export
        logger.debug("export: knowledge graph init failed (non-fatal): %s", e)
        sup_failed = bool(superseded)
        corr_failed = bool(non_superseded)
        graph = None

    if graph is not None and superseded:
        inst_dict = getattr(graph, "__dict__", {}) or {}
        is_mock = type(graph).__module__.startswith("unittest.mock")
        use_rich_sup = "resolve_superseded_by" in inst_dict or (
            not is_mock
            and "get_superseded_by" not in inst_dict
            and inspect.iscoroutinefunction(getattr(type(graph), "resolve_superseded_by", None))
        )
        if use_rich_sup:
            try:
                rich_sup_info = await graph.resolve_superseded_by([i["id"] for i in superseded]) or {}
                replacements = {did: list(info.get("active") or []) for did, info in rich_sup_info.items()}
            except Exception as e:  # noqa: BLE001
                logger.debug("export: supersession resolution failed (non-fatal): %s", e)
                sup_failed = True
        elif inspect.iscoroutinefunction(getattr(graph, "get_superseded_by", None)):
            try:
                replacements = await graph.get_superseded_by([i["id"] for i in superseded]) or {}
            except Exception as e:  # noqa: BLE001
                logger.debug("export: supersession lookup failed (non-fatal): %s", e)
                sup_failed = True

    if graph is not None and non_superseded:
        inst_dict = getattr(graph, "__dict__", {}) or {}
        is_mock = type(graph).__module__.startswith("unittest.mock")
        use_rich_corr = "resolve_corrected_by" in inst_dict or (
            not is_mock
            and "get_corrected_by" not in inst_dict
            and inspect.iscoroutinefunction(getattr(type(graph), "resolve_corrected_by", None))
        )
        if use_rich_corr:
            try:
                rich_corr_info = await graph.resolve_corrected_by([i["id"] for i in non_superseded]) or {}
                corrections = {did: list(info.get("active") or []) for did, info in rich_corr_info.items()}
            except Exception as e:  # noqa: BLE001
                logger.debug("export: correction resolution failed (non-fatal): %s", e)
                corr_failed = True
        elif inspect.iscoroutinefunction(getattr(graph, "get_corrected_by", None)):
            try:
                corrections = await graph.get_corrected_by([i["id"] for i in non_superseded]) or {}
            except Exception as e:  # noqa: BLE001
                logger.debug("export: correction lookup failed (non-fatal): %s", e)
                corr_failed = True

    for item in superseded:
        did = item["id"]
        newer = list(replacements.get(did) or [])
        item["superseded_by"] = newer
        info = rich_sup_info.get(did) or {}
        contested = list(info.get("contested") or [])
        direct = list(info.get("direct") or [])
        row_inc = sup_failed or bool(info.get("truncated"))
        if contested:
            item["contested_replacements"] = contested[:5]
        if direct and direct != newer:
            item["direct_replacements"] = direct[:5]
        if row_inc:
            item["annotations_incomplete"] = True
            item["replacement_state"] = "incomplete"
        elif newer:
            if contested or len(newer) > 1:
                item["replacement_state"] = "multiple"
                item["active_replacements"] = newer[:5]
            else:
                item["replacement_state"] = "single"
        elif contested:
            item["replacement_state"] = "contested"
        elif info.get("had_edges"):
            item["replacement_state"] = "no_active_successor"
        else:
            item["replacement_state"] = "unlinked"

    for item in non_superseded:
        did = item["id"]
        newer = list(corrections.get(did) or [])
        info = rich_corr_info.get(did) or {}
        contested = list(info.get("contested") or [])
        row_inc = corr_failed or bool(info.get("truncated"))
        if newer:
            item["corrected_by"] = newer
            if len(newer) > 1:
                item["active_corrections"] = newer[:5]
        if contested:
            item["contested_corrections"] = contested[:5]
        if info.get("target_state") == "modified_since_correction":
            item["correction_target_state"] = "modified_since_correction"
        if row_inc:
            item["annotations_incomplete"] = True


async def _read_agent_record(db: Any, agent_id: str, limit: int, graph: Any = None) -> dict:
    """One agent's accountability record, read without the EISV estimator.

    Each family is read through its owner's storage API: neutral checkpoints,
    knowledge entries the agent authored, and outcome events. Estimator
    values on outcome rows are kept apart under ``eisv`` (None when unset).
    Findings keep their closure evidence, and a superseded finding names its
    replacements from the knowledge graph's SUPERSEDES edge.
    """
    fetch = limit + 1
    identity = await db.get_identity(agent_id)
    checkpoints = (
        await db.list_identity_checkpoints(identity.identity_id, limit=fetch)
        if identity is not None else []
    )
    unfiltered_findings = _family(await db.kg_query(agent_id=agent_id, limit=fetch), limit)
    await _attach_replacements(unfiltered_findings["items"], graph)
    findings = {
        **unfiltered_findings,
        "items": [
            {k: v for k, v in item.items() if k in _FINDING_FIELDS}
            for item in unfiltered_findings["items"]
        ],
    }
    outcomes = _family(await db.list_agent_outcomes(agent_id, limit=fetch), limit)
    for item in outcomes["items"]:
        snapshot = {k[len("eisv_"):]: item.pop(k, None) for k in _EISV_OUTCOME_KEYS}
        item["eisv"] = snapshot if any(v is not None for v in snapshot.values()) else None
    return {
        "checkpoints": _family(checkpoints, limit),
        "findings": findings,
        "outcomes": outcomes,
    }


def _contained_export_path(export_dir: str, filename: str) -> str | None:
    """Resolve filename under export_dir, or None if it would land outside."""
    base = os.path.realpath(export_dir)
    file_path = os.path.realpath(os.path.join(base, filename))
    if os.path.dirname(file_path) != base:
        return None
    return file_path

@mcp_tool("get_system_history", timeout=20.0, register=False)
async def handle_get_system_history(arguments: Dict[str, Any]) -> Sequence[TextContent]:
    """Export complete governance history for an agent"""
    # Try to get agent_id, but don't fail if not registered - use context agent_id
    from ..context import get_context_agent_id
    agent_id = arguments.get("agent_id")
    context_agent_id = get_context_agent_id()
    
    # Use context agent_id if no explicit agent_id provided
    if not agent_id and context_agent_id:
        agent_id = context_agent_id
    
    # If still no agent_id, try require_registered_agent for onboarding guidance
    if not agent_id:
        agent_id, error = require_registered_agent(arguments)
        if error:
            return [error]  # Returns onboarding guidance if not registered
    
    format_type = arguments.get("format", "json")

    from src.checkin_assessor import assessor_enabled

    if not assessor_enabled():
        return [error_response(
            "This server runs without a check-in assessor, so there is no EISV "
            "history to export. export(action='file', complete_package=true) "
            "exports the record: checkpoints, findings and outcomes.",
            {"agent_id": agent_id, "assessor": "none"},
            error_code="ASSESSOR_DISABLED",
            error_category="state_error",
        )]

    # Load monitor state from disk if not in memory (consistent with get_governance_metrics)
    monitor = mcp_server.get_or_create_monitor(agent_id)
    from src.agent_monitor_state import ensure_hydrated
    await ensure_hydrated(monitor, agent_id)

    # Check if monitor has any history
    if not monitor.state.E_history and not monitor.state.timestamp_history:
        return success_response({
            "format": format_type,
            "history": [],
            "agent_id": agent_id,
            "eisv_labels": get_eisv_glossary(),
            "empty": True,
            "message": "No history available yet for this agent",
            "next_step": "Call sync_state() to generate history",
        })
    
    history_data = monitor.export_history(format=format_type)
    
    # If JSON format, parse it back to a dict to avoid double-encoding in success_response
    if format_type == "json":
        try:
            history_data = json.loads(history_data)
        except Exception as e:
            logger.warning(f"Could not parse history JSON: {e}")
            return [error_response(
                "Export produced malformed JSON",
                error_code="EXPORT_MALFORMED",
                error_category="system_error",
                details={"agent_id": agent_id, "cause": str(e)},
            )]

    return success_response({
        "format": format_type,
        "history": history_data,
        "agent_id": agent_id,
        "eisv_labels": get_eisv_glossary(),
    })

@mcp_tool("export_to_file", timeout=45.0, register=False)
async def handle_export_to_file(arguments: Dict[str, Any]) -> Sequence[TextContent]:
    """Export governance history to a file in the server's data directory"""
    # PROACTIVE GATE: Require agent to be registered
    agent_id, error = require_registered_agent(arguments)
    if error:
        return [error]  # Returns onboarding guidance if not registered
    
    format_type = arguments.get("format", "json")
    custom_filename = arguments.get("filename")
    complete_package = arguments.get("complete_package", False)  # New: export all layers

    if format_type not in _EXPORT_FORMATS:
        return [error_response(
            f"Unsupported export format. Use one of: {', '.join(_EXPORT_FORMATS)}.",
            {"format": format_type},
        )]
    if custom_filename is not None and _invalid_export_stem(custom_filename):
        return [error_response(
            "filename must be a bare name (letters, digits, '_', '-', '.'; no "
            "path separators or '..'). Files are always written to the "
            "server's export directory.",
            {"filename": custom_filename},
        )]
    
    # Load monitor state from disk if not in memory (consistent with get_governance_metrics).
    # The complete package carries the accountability record even when the
    # estimator's history cannot be read, so a monitor failure is kept here
    # and only fails the history-only export.
    monitor = None
    monitor_error = None
    from src.checkin_assessor import assessor_enabled

    no_assessor = not assessor_enabled()
    if no_assessor:
        # No assessor on this server: the record is exported without an
        # estimator history, and no monitor is created to read one.
        if not complete_package:
            return [error_response(
                "This server runs without a check-in assessor, so there is no "
                "EISV history to export. Use complete_package=true for the record.",
                {"agent_id": agent_id, "assessor": "none"},
                error_code="ASSESSOR_DISABLED",
                error_category="state_error",
            )]
    else:
        try:
            monitor = mcp_server.get_or_create_monitor(agent_id)
            from src.agent_monitor_state import ensure_hydrated
            await ensure_hydrated(monitor, agent_id)
        except Exception as e:  # noqa: BLE001 — reported in the package
            monitor_error = type(e).__name__

    if complete_package:
        # Export complete package: metadata + history + validation
        # NOTE: Knowledge layer removed November 28, 2025
        
        # Get metadata: the allowlisted view, never the whole to_dict(),
        # which carries the agent's api_key and bound session key.
        meta = mcp_server.agent_metadata.get(agent_id)
        metadata_dict = _exportable_metadata(meta)
        
        # The accountability record, read without the estimator.
        from src.db import get_db
        record_error = None
        try:
            record = await _read_agent_record(get_db(), agent_id, _RECORD_LIMIT)
        except Exception as e:  # noqa: BLE001 — reported in the package
            record, record_error = None, type(e).__name__

        # EISV history, optional: present when the estimator's state is readable.
        history_dict = {}
        if monitor is not None:
            try:
                history_dict = json.loads(monitor.export_history(format="json"))
            except Exception as e:  # noqa: BLE001 — reported in the package
                monitor_error = type(e).__name__
        
        # Validation checks
        # Check if state exists (monitor is loaded, state file exists, or monitor has history)
        # Check if state exists (non-blocking)
        import asyncio
        loop = asyncio.get_running_loop()
        persisted_state = (
            None if no_assessor
            else await loop.run_in_executor(None, mcp_server.load_monitor_state, agent_id)
        )
        state_exists = monitor is not None and (
            len(monitor.state.V_history) > 0 or
            persisted_state is not None
        )
        
        # Validate metadata consistency
        metadata_consistency_valid = True
        metadata_consistency_errors = []
        if meta:
            metadata_consistency_valid, metadata_consistency_errors = meta.validate_consistency()
        
        validation_checks = {
            "metadata_exists": meta is not None,
            "history_exists": state_exists,
            "metadata_history_sync": (
                meta.total_updates == len(history_dict.get("E_history", [])) 
                if meta and history_dict else False
            ),
            "metadata_consistency": metadata_consistency_valid,
            "metadata_consistency_errors": metadata_consistency_errors if metadata_consistency_errors else None
        }
        
        # Package everything
        package = {
            "agent_id": agent_id,
            "exported_at": datetime.now().isoformat(),
            "export_type": "complete_package",
            "layers": {
                "metadata": metadata_dict,
                "record": record,
                "history": history_dict
            },
            "validation": validation_checks
        }
        if no_assessor:
            package["assessor"] = "none"
        if record_error:
            package["record_error"] = record_error
        if monitor_error:
            package["history_error"] = monitor_error
        
        # Determine filename
        if custom_filename:
            filename = f"{custom_filename}_complete.{format_type}"
        else:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            filename = f"{agent_id}_complete_package_{timestamp}.{format_type}"
        
        # Use data/exports/ for complete packages
        export_dir = os.path.join(mcp_server.project_root, "data", "exports")
        
        # Convert to requested format - wrap in executor to avoid blocking
        if format_type == "json":
            # JSON serialization is CPU-bound and can block for large packages
            import asyncio
            loop = asyncio.get_running_loop()
            export_data = await loop.run_in_executor(None, lambda: json.dumps(package, indent=2))
        else:
            # CSV not supported for complete package (too complex)
            return [error_response(
                "CSV format not supported for complete package export. Use 'json' format.",
                {"format": format_type, "complete_package": True}
            )]
    else:
        # Original behavior: export history only (backward compatible)
        if monitor is None:
            return [error_response(
                "EISV history could not be read for this agent. "
                "Use complete_package=true for the record without it.",
                {"agent_id": agent_id, "history_error": monitor_error},
            )]
        history_data = monitor.export_history(format=format_type)
        export_data = history_data
        
        # Determine filename
        if custom_filename:
            filename = f"{custom_filename}.{format_type}"
        else:
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            filename = f"{agent_id}_history_{timestamp}.{format_type}"
        
        # Use data/history/ for history-only exports
        export_dir = os.path.join(mcp_server.project_root, "data", "history")
    
    # Write file (non-blocking - run in executor)
    file_path = _contained_export_path(export_dir, filename)
    if file_path is None:
        return [error_response(
            "Export path resolves outside the export directory.",
            {"filename": filename},
        )]
    try:
        import asyncio
        loop = asyncio.get_running_loop()
        
        def _write_file_sync():
            """Synchronous file write function - runs in executor to avoid blocking event loop"""
            # Create directory if needed (inside executor to avoid blocking).
            # A directory this creates is private to the server's user; an
            # existing one keeps the mode its operator gave it.
            os.makedirs(export_dir, mode=0o700, exist_ok=True)

            # Open relative to the directory we validated, refusing symlinks
            # at both steps (a path check followed by open(path) leaves a
            # window to swap in a symlink), and truncate only after fstat
            # shows a plain file with a single link: O_TRUNC through a planted
            # hard link would rewrite a file outside this directory.
            dir_fd = os.open(
                os.path.dirname(file_path),
                os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
            )
            try:
                fd = os.open(
                    os.path.basename(file_path),
                    os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=dir_fd,
                )
            finally:
                os.close(dir_fd)
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                st = os.fstat(f.fileno())
                if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                    raise PermissionError("export target is not a plain, singly linked file")
                # The create mode applies only to a new file. An export
                # overwritten by name may predate 0600 (exports were
                # written 0644), so it is narrowed on the open descriptor
                # before anything is written to it.
                if stat.S_IMODE(st.st_mode) != 0o600:
                    os.fchmod(f.fileno(), 0o600)
                os.ftruncate(f.fileno(), 0)
                f.write(export_data)
                f.flush()  # Ensure buffered data written
                os.fsync(f.fileno())  # Ensure written to disk
                return os.fstat(f.fileno()).st_size
        
        # Run file I/O in executor to avoid blocking event loop
        file_size = await loop.run_in_executor(None, _write_file_sync)
        
        return success_response({
            "message": "Complete package exported successfully" if complete_package else "History exported successfully",
            "file_path": file_path,
            "filename": filename,
            "format": format_type,
            "agent_id": agent_id,
            "file_size_bytes": file_size,
            "complete_package": complete_package,
            "layers_included": ["metadata", "record", "history", "validation"] if complete_package else ["history"]
        })
    except Exception as e:
        return [error_response(f"Failed to write file: {str(e)}", {"file_path": str(file_path)})]
