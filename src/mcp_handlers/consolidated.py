"""
Consolidated MCP Tool Handlers

Reduces cognitive load for AI agents by consolidating related tools into a
single ``action``-dispatched tool each: knowledge, agent, calibration, config,
export, observe, admin, and dialectic.

The authoritative per-tool action list is the ``actions={}`` map passed to each
``action_router`` below — the router derives the tool description and the
error-recovery action list from it, so this docstring deliberately does NOT
enumerate actions (that enumeration drifted: it once claimed dialectic had only
``get, list`` when it routes eight actions). Read the ``actions={}`` block, not
prose, for what a tool can do.

Each consolidated tool uses an 'action' parameter to select the operation.
Original tools remain available for backwards compatibility.
"""

from functools import wraps
from typing import Any, Awaitable, Callable, Dict, Sequence

from mcp.types import TextContent

from src.knowledge_notices import handle_knowledge_notices
from .decorators import action_router
from .utils import success_response

# Import original handlers to delegate to
from .knowledge.handlers import (
    handle_store_knowledge_graph,
    handle_search_knowledge_graph,
    handle_get_knowledge_graph,
    handle_list_knowledge_graph,
    handle_update_discovery_status_graph,
    handle_get_discovery_details,
    handle_knowledge_note,
    handle_cleanup_knowledge_graph,
    handle_synthesize_knowledge_graph,
    handle_get_lifecycle_stats,
    handle_supersede_discovery,
    handle_promote_memory_claim,
    handle_audit_knowledge_graph,
)
from .lifecycle.handlers import (
    handle_list_agents,
    handle_get_agent_metadata,
    handle_update_agent_metadata,
    handle_archive_agent,
    handle_resume_agent,
    handle_delete_agent,
    handle_release_presence,
)
from .admin.calibration import (
    handle_check_calibration,
    handle_update_calibration_ground_truth,
    handle_backfill_calibration_from_dialectic,
    handle_rebuild_calibration,
)
from .admin.handlers import (
    handle_get_telemetry_metrics,
    handle_get_server_info,
    handle_get_connection_status,
    handle_get_workspace_health,
    handle_get_tool_usage_stats,
    handle_reset_monitor,
    handle_cleanup_stale_locks,
    handle_debug_request_context,
    handle_validate_file_path,
)
from .admin.config import (
    handle_get_thresholds,
    handle_set_thresholds,
)
from .introspection.export import (
    handle_get_system_history,
    handle_export_to_file,
)
from .observability.handlers import (
    handle_observe_agent,
    handle_compare_agents,
    handle_compare_me_to_similar,
    handle_detect_anomalies,
    handle_aggregate_metrics,
    handle_outcome_evidence,
    handle_audit_events,
    handle_bridge_summary,
)
from .dialectic.handlers import (
    REQUEST_REVIEW_TIMEOUT,
    handle_get_dialectic_session,
    handle_list_dialectic_sessions,
    handle_quick_dialectic,
    handle_request_dialectic_review,
    handle_submit_thesis,
    handle_submit_antithesis,
    handle_submit_synthesis,
    handle_submit_consult,
    handle_reassign_reviewer,
    handle_reconcile_resolution_effect,
)


def _has_bound_observe_operator_identity() -> bool:
    try:
        from .context import get_context_agent_id, get_session_proof_origin

        if not get_context_agent_id():
            return False
        return get_session_proof_origin() != "server_inferred"
    except Exception:
        return False


def _observe_operator_refusal(
    action: str,
    arguments: Dict[str, Any],
    *,
    tool_name: str = "observe",
) -> Sequence[TextContent]:
    from .identity_bootstrap import strict_identity_refusal_payload

    stay_read_only = (
        {
            "action": "stay_read_only",
            "call": "use_tool(tool_name='admin', arguments={'action': 'server_info'})",
            "when": "You need pre-onboard server status or connectivity info only.",
        }
        if tool_name == "admin"
        else {
            "action": "stay_read_only",
            "call": "use_tool(tool_name='observe', arguments={'action': 'aggregate'})",
            "when": "You need pre-onboard fleet-level read data only.",
        }
    )
    safe_options = [
        {
            "action": "retry_with_client_session_id",
            "call": (
                f"use_tool(tool_name='{tool_name}', arguments={{'action': '{action}', "
                "'client_session_id': '<your client_session_id>'})"
            ),
            "when": (
                "This process already called start_session(); pass its "
                "client_session_id instead of minting a second identity."
            ),
        },
        {
            "action": "start_fresh",
            "call": "start_session(force_new=true)",
            "when": "This is a new process-instance with no causal predecessor.",
        },
        {
            "action": "declare_lineage",
            "call": (
                "start_session(force_new=true, parent_agent_id=<prior UUID>, "
                "spawn_reason='explicit')"
            ),
            "when": "A finished predecessor explicitly handed this work to you.",
        },
        stay_read_only,
    ]
    if tool_name == "observe":
        # Not offered as read-only: an anomaly scan records each newly
        # detected anomaly as an `anomaly_detected` audit row (deduped
        # per change, handle_detect_anomalies). It still serves unbound,
        # so it stays on the list, labeled for what it does.
        safe_options.append(
            {
                "action": "scan_anomalies",
                "call": "use_tool(tool_name='observe', arguments={'action': 'anomalies'})",
                "when": (
                    "You need pre-onboard fleet anomaly data. Not read-only: "
                    "newly detected anomalies are recorded to the audit trail."
                ),
            }
        )

    return success_response(
        strict_identity_refusal_payload(
            tool_name,
            hint=(
                f"{tool_name}(action='{action}') is an operator observability "
                "surface and requires a bound governance identity before "
                "returning telemetry or audit evidence."
            ),
            next_step=(
                "Pass your existing client_session_id if already bound, or call "
                f"start_session(force_new=true) and retry via use_tool(tool_name='{tool_name}', ...) "
                "with the returned client_session_id."
            ),
            safe_options=safe_options,
            surface_context={
                "tool": tool_name,
                "action": action,
                "requirement": "operator_observability_identity",
            },
        ),
        arguments=arguments,
    )


def _observe_operator_action(
    action: str,
    handler: Callable[[Dict[str, Any]], Awaitable[Sequence[TextContent]]],
    *,
    tool_name: str = "observe",
) -> Callable[[Dict[str, Any]], Awaitable[Sequence[TextContent]]]:
    @wraps(handler)
    async def guarded(arguments: Dict[str, Any]) -> Sequence[TextContent]:
        if _has_bound_observe_operator_identity():
            return await handler(arguments)
        return _observe_operator_refusal(action, arguments, tool_name=tool_name)

    return guarded

# ============================================================
# Consolidated Knowledge Graph Tool
# ============================================================

handle_knowledge = action_router(
    "knowledge",
    actions={
        "store": handle_store_knowledge_graph,
        "search": handle_search_knowledge_graph,
        "get": handle_get_knowledge_graph,
        "list": handle_list_knowledge_graph,
        "update": handle_update_discovery_status_graph,
        "details": handle_get_discovery_details,
        "note": handle_knowledge_note,
        "cleanup": handle_cleanup_knowledge_graph,
        "synthesize": handle_synthesize_knowledge_graph,
        "stats": handle_get_lifecycle_stats,
        "supersede": handle_supersede_discovery,
        "promote": handle_promote_memory_claim,
        "audit": handle_audit_knowledge_graph,
        "notices": handle_knowledge_notices,
    },
    timeout=120.0,
    description="Unified knowledge graph operations",
    # #425 action-level identity: browsable READS may serve unbound
    # (fleet-scoped KG queries — the dashboard's search/stats calls);
    # every write/admin action stays identity-gated.
    pre_onboard_actions={"search", "get", "list", "details", "stats"},
    param_maps={
        "search": {"query": "search_query"},
        "store": {"content": "details"},  # Allow 'content' as alias for 'details'
        "update": {"content": "details"},  # Allow 'content' as alias for 'details'
        "promote": {"content": "details"},
        "note": {"content": "summary"},
    },
    examples=[
        "knowledge(action='store', summary='Found bug in auth', discovery_type='bug_found')",
        "knowledge(action='search', query='authentication issues')",
        "knowledge(action='note', content='Remember to check cache')",
        "knowledge(action='promote', discovery_id='memory-id', evidence_ids=['finding-id'], summary='Verified claim', verification_basis='tests passed', decision_standard='independent source agrees')",
        "knowledge(action='synthesize')  # roll up the densest topics into summaries",
        "knowledge(action='synthesize', topic='identity', dry_run=true)",
    ],
)

# ============================================================
# Consolidated Agent Lifecycle Tool
# ============================================================

handle_agent = action_router(
    "agent",
    actions={
        "list": handle_list_agents,
        "get": handle_get_agent_metadata,
        "update": handle_update_agent_metadata,
        "archive": handle_archive_agent,
        "resume": handle_resume_agent,
        "delete": handle_delete_agent,
        "release_presence": handle_release_presence,
    },
    timeout=20.0,
    description="Unified agent lifecycle operations",
    # #425 action-level identity: fleet reads unbound; lifecycle writes
    # (update/archive/resume/delete) stay identity-gated — the dashboard's
    # operator buttons will need an operator credential under strict.
    pre_onboard_actions={"list", "get"},
    examples=[
        "agent(action='list')",
        "agent(action='get', agent_id='claude-opus-20251215')",
        "agent(action='update', tags=['explorer', 'governance'])",
        "agent(action='archive', agent_id='<the target agent's UUID>')",
        "agent(action='resume', agent_id='stuck-agent-id')",
        "agent(action='release_presence')  # on clean exit, so a successor can declare this agent as parent",
    ],
)

# ============================================================
# Consolidated Calibration Tool
# ============================================================

handle_calibration = action_router(
    "calibration",
    actions={
        "check": handle_check_calibration,
        "update": handle_update_calibration_ground_truth,
        "backfill": handle_backfill_calibration_from_dialectic,
        "rebuild": handle_rebuild_calibration,
    },
    timeout=60.0,
    description="Unified calibration operations",
    default_action="check",
    # #425 action-level identity: 'check' is a fleet-scoped read (the
    # dashboard's check_calibration); update/backfill/rebuild mutate
    # calibration state.
    pre_onboard_actions={"check"},
    examples=[
        "calibration(action='check')",
        "calibration(action='update', ground_truth=True)",
    ],
)

# ============================================================
# Consolidated Config Tool
# ============================================================

handle_config = action_router(
    "config",
    actions={
        "get": handle_get_thresholds,
        "set": handle_set_thresholds,
    },
    timeout=15.0,
    description="Unified threshold configuration operations",
    default_action="get",
    # #425 action-level identity: threshold reads unbound; 'set' is an
    # operator write.
    pre_onboard_actions={"get"},
    examples=[
        "config(action='get')",
        "config(action='set', thresholds={'PAUSE_RISK_THRESHOLD': 0.75})",
    ],
)

# ============================================================
# Consolidated Export Tool
# ============================================================

handle_export = action_router(
    "export",
    actions={
        "history": handle_get_system_history,
        "file": handle_export_to_file,
    },
    timeout=45.0,
    description="Unified export operations",
    default_action="history",
    examples=[
        "export(action='history', format='json')",
        "export(action='file', format='json', filename='my_export')",
    ],
)

# ============================================================
# Consolidated Observe Tool
# ============================================================

handle_observe = action_router(
    "observe",
    actions={
        "agent": handle_observe_agent,
        "compare": handle_compare_agents,
        "similar": handle_compare_me_to_similar,
        "anomalies": handle_detect_anomalies,
        "aggregate": handle_aggregate_metrics,
        "telemetry": _observe_operator_action(
            "telemetry", handle_get_telemetry_metrics
        ),
        "audit_events": _observe_operator_action("audit_events", handle_audit_events),
        "outcome_evidence": _observe_operator_action(
            "outcome_evidence", handle_outcome_evidence
        ),
        "bridge": _observe_operator_action("bridge", handle_bridge_summary),
    },
    timeout=15.0,
    description="Unified observability operations",
    # #425 action-level identity: the analysis reads (incl. the
    # dashboard's anomalies/compare) serve unbound; telemetry,
    # audit_events, outcome_evidence, and bridge are operator surfaces and stay
    # identity-gated.
    pre_onboard_actions={"agent", "compare", "similar", "anomalies", "aggregate"},
    examples=[
        "observe(action='agent', target_agent_id='claude-opus-20251215')",
        "observe(action='compare', agent_ids=['agent1', 'agent2'])",
        "observe(action='similar')",
        "observe(action='anomalies')",
        "observe(action='aggregate')",
        "observe(action='telemetry')",
        "observe(action='audit_events', event_type='continuity_token_deprecated_accept', since='14d')",
        "observe(action='outcome_evidence', diagnostic='claim_only_task_completed')",
        "observe(action='bridge', since='24h')",
    ],
)

# ============================================================
# Consolidated Admin / Diagnostics Tool
# ============================================================

handle_admin = action_router(
    "admin",
    actions={
        "server_info": handle_get_server_info,
        "connections": handle_get_connection_status,
        "workspace_health": handle_get_workspace_health,
        "tool_usage": handle_get_tool_usage_stats,
        "telemetry": _observe_operator_action(
            "telemetry", handle_get_telemetry_metrics, tool_name="admin"
        ),
        "debug_context": _observe_operator_action(
            "debug_context", handle_debug_request_context, tool_name="admin"
        ),
        "validate_path": handle_validate_file_path,
        "reset_monitor": _observe_operator_action(
            "reset_monitor", handle_reset_monitor, tool_name="admin"
        ),
        "cleanup_locks": handle_cleanup_stale_locks,
    },
    timeout=20.0,
    description="Unified admin/diagnostics operations",
    # #425 action-level identity: only the cheap protocol/connectivity reads
    # (server_info and connections) serve unbound. Every other diagnostic/
    # maintenance action stays identity-gated, preserving each standalone
    # tool's current requirement.
    pre_onboard_actions={"server_info", "connections"},
    examples=[
        "admin(action='server_info')",
        "admin(action='workspace_health')",
        "admin(action='tool_usage', window_hours=168)",
        "admin(action='telemetry', include_calibration=false)",
        "admin(action='validate_path', file_path='docs/notes.md')",
        "admin(action='cleanup_locks', dry_run=true)",
    ],
)

# ============================================================
# Consolidated Dialectic Tool
# ============================================================

handle_dialectic = action_router(
    "dialectic",
    actions={
        "get": handle_get_dialectic_session,
        "list": handle_list_dialectic_sessions,
        "quick": handle_quick_dialectic,
        "request": handle_request_dialectic_review,
        "thesis": handle_submit_thesis,
        "antithesis": handle_submit_antithesis,
        "synthesis": handle_submit_synthesis,
        "record_external_verdict": handle_submit_consult,
        "consult": handle_submit_consult,
        "reassign": handle_reassign_reviewer,
        "reconcile_effect": handle_reconcile_resolution_effect,
    },
    # This router wait_for is the outer ceiling, so it must clear the slowest
    # action with headroom. That is action='request' in its one-call form,
    # which runs submit_thesis's full inline synthetic review plus session
    # creation. Derived (#1442) — the previous hand-set 90s "cleared" the
    # submit_thesis timeout (90s) with zero actual headroom, the same drift
    # shape that broke the one-call path. Other actions return fast.
    timeout=REQUEST_REVIEW_TIMEOUT + 10.0,
    description="Dialectic operations",
    default_action="list",
    # #425 action-level identity: session browsing (get/list) serves
    # unbound; every session-mutating action stays identity-gated.
    pre_onboard_actions={"get", "list"},
    examples=[
        "dialectic(action='list')",
        "dialectic(action='get', session_id='abc123')",
        "dialectic(action='quick', issue_description='Should I proceed?', position='Proceed after tests pass')",
        "dialectic(action='request', issue_description='Agent stuck in loop')",
        "dialectic(action='thesis', session_id='abc123', root_cause='...', proposed_conditions=[...])",
        "dialectic(action='synthesis', session_id='abc123', agrees=True, reasoning='...', proposed_conditions=[...])",
        "dialectic(action='record_external_verdict', session_id='abc123', reasoning='...', agrees=False, reviewer_provenance={'backend': 'codex-cli', 'consult_source': '...'})",
        "dialectic(action='reconcile_effect', session_id='abc123')",
    ],
    # The flat schema takes all 31 parameters on every action, so a call can
    # file `proposed_conditions` with an antithesis or `concerns` with a
    # thesis, succeed, and record nothing from them. A successful response now
    # names them. This router qualifies because no action forwards the
    # caller's arguments to another's handler (request builds the thesis
    # arguments itself) and none of its parameters is read by the response
    # envelope instead of the handler.
    report_unused_parameters=True,
)
