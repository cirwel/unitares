"""Records tool call telemetry to JSONL + audit.tool_usage.

Shared between STDIO transport (src/mcp_server_std.py), HTTP transport
(src/services/http_tool_service.py) and the MCP-protocol tool wrapper
(src/tool_registration.py). JSONL write is synchronous; DB write is
fire-and-forget via create_tracked_task so request handlers never await
asyncpg (anyio-asyncio deadlock rule).

Payload discriminator (#1387). ``audit.tool_usage.tool_name`` alone cannot
answer "did an agent request a dialectic review?": ``dialectic`` is an
action_router, so ``dialectic(action='request')`` (a review request) and
``dialectic(action='list')`` (a dashboard read of the sessions table) are the
same row. ``build_tool_usage_payload`` writes a STRICTLY ALLOWLISTED,
three-key discriminator into the already-plumbed ``payload`` jsonb column.
The allowlist is a whitelist enforced in code, not a convention: no caller
value other than the action token ever reaches the payload, and that token is
clamped to the tool's own routing vocabulary.
"""

from __future__ import annotations

import json
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Dict, Iterator, Optional, Tuple
from uuid import UUID

from src.logging_utils import get_logger
from src.tool_call_sets import call_set

logger = get_logger(__name__)


def _payload_from_result(result: Any) -> Optional[dict]:
    """Best-effort extraction of the JSON payload dict from a dispatched tool result.

    Handlers return either a single-element list of MCP TextContent (whose .text is
    a JSON string) or already-decoded data. Returns the decoded dict, or None when
    the result is not a recognizable JSON object (treated as success — no signal).
    """
    if isinstance(result, dict):
        return result
    # All known error-bearing responses put the payload in element 0; inspect it
    # regardless of list length so a multi-element response can't hide a failure.
    if isinstance(result, (list, tuple)) and result and hasattr(result[0], "text"):
        try:
            decoded = json.loads(result[0].text)
        except (json.JSONDecodeError, TypeError, AttributeError):
            return None
        return decoded if isinstance(decoded, dict) else None
    return None


# error_category values that are caused by governance (EISV) rather than by the
# caller or the substrate. AGENT_PAUSED / AGENT_ARCHIVED gate-refusals carry
# error_category="state_error"; counting them as tool failures would re-import the
# circularity this label exists to avoid (a paused agent's later calls fail ONLY
# because EISV paused it). Treat as no-signal to keep tool_usage.success EISV-blind.
_EISV_CAUSED_ERROR_CATEGORIES = frozenset({"state_error"})


# The #425 typed identity refusal is deliberately shaped as a SUCCESS response
# (``strict_identity_refusal_payload`` docstring: "A structured success-shape,
# not an error: error responses invite retry-with-mint catch paths and would
# reintroduce the ghost leak"). Every emission point wraps it in
# ``success_response``, which spreads it at the top level under
# ``success: True`` — so the plain ``success is False`` test below cannot see
# it, and a refused call would audit as a SUCCEEDING anonymous call.
#
# That is the exact poisoning the REST gate already works around by hand
# (``http_tool_service.execute_http_tool`` records success=False /
# error_type="identity_required" at its pre-dispatch refusal). Detecting the
# shape here extends that honesty to every OTHER refusal emission point —
# identity_step (MCP dispatch), consolidated.py, updates/phases.py Path-C,
# identity/handlers.py Path-B — none of which had a hand-written recorder.
#
# ``rollout_flag`` is set unconditionally by ``strict_identity_refusal_payload``
# and by nothing else in the codebase, so it is a precise single-sourced
# marker: no other success payload can false-positive on it.
# The predicate moved next to the builder it tests for
# (``identity_bootstrap.strict_identity_refusal_payload``) when a second
# consumer appeared: the experience envelope had its own success/error guard
# and no way to ask this question.
#
# Imported function-locally, matching this module's existing convention for
# every other ``mcp_handlers`` reference. A module-scope import here costs
# real startup: this module is imported at module scope by the transport entry
# points (``tool_registration.py``, ``mcp_server_std.py``,
# ``services/http_tool_service.py``), and importing any ``src.mcp_handlers``
# submodule executes that package's ``__init__``, which pulled 86 modules and
# ~0.55s where this file previously loaded none.


def _identity_refusal_status(payload: Any) -> Optional[str]:
    """Thin local alias for the single-sourced predicate; see identity_bootstrap."""
    from src.mcp_handlers.identity_bootstrap import identity_refusal_status

    return identity_refusal_status(payload)


def classify_tool_result(result: Any) -> Tuple[bool, Optional[str]]:
    """Distinguish a genuine, EISV-blind tool failure from a successful call (possibly
    carrying a governance verdict) by inspecting the result payload.

    Only ``error_response()`` sets ``success: False`` (validation/auth/state/system
    errors). ``success_response()`` always sets ``success: True`` and spreads any
    governance ``verdict`` (pause/reject) into the payload — those are SUCCESSFUL
    tool calls and must NOT be flagged as failures. ``state_error`` refusals are
    excluded too: they are governance-caused (see ``_EISV_CAUSED_ERROR_CATEGORIES``),
    so counting them would make the label circular. The one success-SHAPED result
    that is not a success is the #425 typed identity refusal — see
    ``_identity_refusal_status``. Returns ``(success, error_type)``.
    """
    payload = _payload_from_result(result)
    refusal_status = _identity_refusal_status(payload)
    if refusal_status is not None:
        return False, refusal_status
    if isinstance(payload, dict) and payload.get("success") is False:
        category = payload.get("error_category")
        if category in _EISV_CAUSED_ERROR_CATEGORIES:
            return True, None  # governance-caused refusal — not an EISV-blind failure
        # Legacy error_response() refusals (e.g. the reserved-prefix guard in
        # validators.py) carry only a details-spread "error_type" — without
        # this fallback they audit as generic "tool_error". Six months of
        # reserved_prefix refusals (~820k rows, surfaced by #543) were
        # indistinguishable from real failures until a live repro.
        error_type = (
            category
            or payload.get("error_code")
            or payload.get("error_type")
            or "tool_error"
        )
        return False, str(error_type)
    return True, None


# Tools whose successful response MINTS (or freshly resolves) the caller's
# identity. Their audit rows can never be attributed from the request side —
# the UUID does not exist until the handler returns — so attribution falls
# back to the response payload. Kept to the minting family on purpose: a
# generic response-side fallback would silently re-attribute every
# auto-minted anonymous call and change the meaning of existing
# agent_id=NULL rows. Found 2026-06-12: onboard rows carried agent_id=NULL,
# making onboard→first-checkin conversion unmeasurable from audit.tool_usage.
# Matched on the call, so every alias of onboard (start_session, init, login,
# register, start) is covered with it; the set once named start_session and
# missed the other four.
_IDENTITY_MINTING_TOOLS = call_set("tool_usage.identity_minting", tools={"onboard"})


# Off-path activity that proves process liveness without going through the
# ceremonial process_agent_update handler. The check-in path already refreshes
# presence directly; keep this list to value-bearing tools that otherwise leave
# onboard+work agents with an expiring agent:/ lease. Matched on the call, so
# the workflow names agents are taught (store_finding, update_finding,
# search_shared_memory -> knowledge; record_result -> outcome_event) refresh
# exactly as their tools do. The set used to list two legacy names and none
# of those four.
_PRESENCE_REFRESH_TOOLS = call_set(
    "tool_usage.presence_refresh",
    tools={"knowledge", "search_knowledge_graph", "leave_note", "outcome_event", "observe"},
)


def _is_uuid_like(value: Optional[str]) -> bool:
    if not value:
        return False
    try:
        UUID(str(value))
    except (TypeError, ValueError):
        return False
    return True


def _schedule_presence_refresh(
    *,
    tool_name: str,
    agent_id: Optional[str],
    success: bool,
    session_id: Optional[str],
) -> None:
    """Refresh agent:/ presence for successful off-path value activity."""
    if (
        not success
        or not _PRESENCE_REFRESH_TOOLS.matches(tool_name)
        or not _is_uuid_like(agent_id)
    ):
        return
    try:
        from src.mcp_handlers.identity.agent_presence_lease import (
            schedule_agent_presence_heartbeat,
        )

        schedule_agent_presence_heartbeat(str(agent_id), session_id)
    except Exception as e:  # pragma: no cover - observability must never break tools
        logger.debug(f"agent presence refresh scheduling failed (non-fatal): {e}")


def resolve_minted_agent_id(tool_name: str, agent_id: Optional[str], result: Any) -> Optional[str]:
    """Return the audit-attribution agent_id for a completed tool call.

    Request-side identity always wins. For identity-minting tools with no
    request-side identity, fall back to the UUID in the response payload —
    top-level ``uuid`` (canonical onboard), ``agent_uuid`` (the start_session
    envelope, which omits ``raw_governance`` for a plain fresh mint),
    ``raw_governance.uuid`` (an alias envelope that kept the record), or
    ``agent_signature.uuid``. Returns the
    incoming ``agent_id`` unchanged in every other case; never raises.
    """
    if not _IDENTITY_MINTING_TOOLS.matches(tool_name):
        return agent_id
    payload = _payload_from_result(result)
    if isinstance(payload, dict):
        raw = payload.get("raw_governance")
        signature = payload.get("agent_signature")
        minted_uuid = (
            payload.get("uuid")
            or payload.get("agent_uuid")
            or (raw.get("uuid") if isinstance(raw, dict) else None)
            or (signature.get("uuid") if isinstance(signature, dict) else None)
        )
        if (
            minted_uuid
            and payload.get("success") is not False
            and "error" not in payload
            and _identity_refusal_status(payload) is None
        ):
            minted_csid = payload.get("client_session_id") or (
                raw.get("client_session_id") if isinstance(raw, dict) else None
            )
            try:
                from src.checkin_experiment import note_onboard_exposure

                note_onboard_exposure(
                    agent_id=str(minted_uuid),
                    minted_session_id=minted_csid,
                )
            except Exception as exc:  # pragma: no cover - telemetry never breaks calls
                logger.debug(f"onboard exposure telemetry skipped (non-fatal): {exc}")
        if agent_id:
            return agent_id
        return str(minted_uuid) if minted_uuid else agent_id
    return agent_id


# ---------------------------------------------------------------------------
# Action discriminator payload (#1387)
# ---------------------------------------------------------------------------

# The COMPLETE set of keys that may appear in a tool_usage payload written by
# this module. A whitelist, not a blacklist: an argument key that is not
# produced by the builder below can never reach the payload, even if someone
# adds it to a Pydantic schema later. Enforced twice — the builder only ever
# emits these, and `_sanitize_payload` drops anything else before the write.

# Tools that pick their handler with a SECOND bounded selector BEFORE `action`,
# mapped to the parameter that does it. For a two-level tool the sub-action
# alone is not the discriminator: `cirs_protocol` routes five protocols through
# one `action` vocabulary, so `query` covers four of them and `emit` two, and a
# row carrying only the action cannot answer "did an agent broadcast a void
# alert". The selector is admitted on exactly the property that already admits
# `action`: it resolves to a member of a bounded server-side vocabulary or to a
# fixed marker, never to caller text. Authorship is not the test — `action` is
# caller-supplied too. Add an entry only for a selector whose schema pins it to
# a Literal; the vocabulary is read from that schema below, so it cannot drift
# from what validation admits.
_SECONDARY_SELECTOR_FIELDS: Dict[str, str] = {"cirs_protocol": "protocol"}

_ALLOWED_PAYLOAD_KEYS = frozenset(
    {"action", "canonical_tool", "action_source", "via", "actor_source"}
    | set(_SECONDARY_SELECTOR_FIELDS.values())
)

# Written instead of the caller's action string when the action does not
# belong to the tool's own routing vocabulary (external plugin router, typo,
# an action added without updating the router map). Closes the cardinality
# hole where `dialectic(action="<4KB of junk>")` becomes a GROUP BY key.
_ACTION_UNLISTED = "action_unlisted"

# The same clamp, one level up: a selector value outside the schema's Literal.
_SELECTOR_UNLISTED = "{field}_unlisted"

_selector_vocabularies: Dict[str, frozenset] = {}


def _selector_vocabulary(tool_name: str, field: str) -> frozenset:
    """The values ``field`` accepts on ``tool_name``, read from the validated
    schema rather than hand-listed, so the clamp cannot admit a token dispatch
    would reject. Cached per (tool, field). Never raises: an unreadable schema
    yields an empty set, which clamps every value rather than echoing one.
    """
    key = f"{tool_name}.{field}"
    cached = _selector_vocabularies.get(key)
    if cached is not None:
        return cached
    values: frozenset = frozenset()
    try:
        from typing import get_args

        from src.tool_schemas import get_pydantic_schemas

        model = get_pydantic_schemas().get(tool_name)
        model_field = (getattr(model, "model_fields", {}) or {}).get(field)
        if model_field is not None:
            values = frozenset(
                str(v).lower()
                for v in get_args(model_field.annotation)
                if isinstance(v, str)
            )
    except Exception as e:  # pragma: no cover - telemetry must never break a tool
        logger.debug(f"selector vocabulary unavailable for {key} (non-fatal): {e}")
    _selector_vocabularies[key] = values
    return values

# Defense in depth. Every value the builder emits is already a bounded
# server-side literal (a routing-table key, a tool-registry name, or one of
# three source constants), so this cap can only ever fire if the clamp is
# bypassed by a future edit. 64 is comfortably above the longest real value.
_MAX_PAYLOAD_VALUE_LEN = 64

# The gateway a call re-entered through, if any. use_tool re-enters the
# target's own transport path, which records the row under the TARGET's name,
# so without this a gateway call is indistinguishable from a direct one and
# use_tool has no row of its own at all. Values are fixed gateway names.
_ENTRY_GATEWAY: ContextVar[Optional[str]] = ContextVar("tool_usage_entry_gateway", default=None)


@contextmanager
def entered_via(gateway: str) -> Iterator[None]:
    """Mark tool_usage rows written inside this block with ``via=gateway``."""
    token = _ENTRY_GATEWAY.set(gateway)
    try:
        yield
    finally:
        _ENTRY_GATEWAY.reset(token)


def _sanitize_payload(payload: Any) -> Optional[Dict[str, str]]:
    """Drop anything not on the allowlist; coerce to flat str->str. Never raises.

    Applied at the write boundary so that even a caller passing a hand-built
    dict (tests, a future call site) cannot land a credential, a free-text
    field, or a nested structure in ``audit.tool_usage.payload``.
    """
    if not isinstance(payload, dict) or not payload:
        return None
    try:
        clean: Dict[str, str] = {}
        for key, value in payload.items():
            if key not in _ALLOWED_PAYLOAD_KEYS:
                continue
            if not isinstance(value, str) or not value:
                continue
            if len(value) > _MAX_PAYLOAD_VALUE_LEN:
                continue
            clean[key] = value
        return clean or None
    except Exception as e:  # pragma: no cover - telemetry must never break a tool
        logger.debug(f"tool_usage payload sanitize failed (non-fatal): {e}")
        return None


def build_tool_usage_payload(
    tool_name: str, arguments: Any
) -> Optional[Dict[str, str]]:
    """Build the bounded action discriminator for one tool call. Never raises.

    MUST be called BEFORE dispatch. ``params_step.resolve_alias`` mutates the
    CALLER'S dict in place (``arguments["action"] =
    alias_info.inject_action``), so a post-dispatch build would see an
    alias-injected action as caller-explicit and every ``request_review`` row
    would claim ``action_source="explicit"``.

    Do NOT read the converse into that. ``run_tool_dispatch_pipeline`` DOES
    make a copy — ``params_step.validate_params`` rebinds ``arguments =
    validated_dict`` for every tool with a Pydantic schema (and
    ``apply_param_aliases`` can rebind before it) — so anything a HANDLER
    writes into ``arguments`` afterwards is invisible to the caller's dict.
    That is why ``resolve_dispatch_bound_agent_id`` reads
    ``_middleware_identity_result`` (attached in ``resolve_identity``, before
    the rebind) rather than the handler's later ``arguments["agent_id"]``.

    Shape (max five keys, all ``str``, no nesting):

      ``action``         the resolved sub-action, clamped to the tool's own
                         ``known_actions`` routing map, or ``action_unlisted``.
                         Absent for single-purpose tools — ``payload`` stays
                         ``'{}'`` for the ~97% of rows (get_governance_metrics,
                         list_agents, process_agent_update, ...) where a
                         sub-action is not a coherent question.
      ``canonical_tool`` only when the invoked name differs from the canonical
                         one, so ``COALESCE(payload->>'canonical_tool',
                         tool_name)`` recovers the canonical view while
                         ``tool_name`` keeps recording what the caller typed.
      ``action_source``  explicit | alias_injected | default. Load-bearing:
                         ``dialectic`` defaults to ``list``, so without this a
                         router default is indistinguishable from an agent
                         explicitly asking.
      ``protocol``       only for a tool in ``_SECONDARY_SELECTOR_FIELDS``,
                         which picks its handler one level above ``action``.
                         Clamped to the schema's own ``Literal`` or written as
                         ``protocol_unlisted``. Without it ``cirs_protocol``
                         rows merge the protocols that share an action token.
      ``via``            only when the call re-entered through a gateway
                         (``use_tool``); the row keeps the target's name.

    The test is BOUNDEDNESS, not authorship. Every value here resolves to a
    member of a server-side vocabulary (a routing-table key, a tool-registry
    name) or to one of a few fixed markers, and ``_MAX_PAYLOAD_VALUE_LEN`` caps
    it regardless. Saying "no caller-authored value" would be the wrong rule
    and was never the real one: ``action`` is caller-supplied too, and is safe
    because it is clamped, not because of who typed it.

    Deliberately absent, by that rule: no ``continuity_token`` (a signed HMAC
    ownership proof, and a legal parameter on nearly every tool), no free text
    (``issue_description``, ``reasoning``, ``reflection``, ``query``, ...), no
    structures, no paths, and no identifiers that are already columns
    (``agent_id``, ``client_session_id``) — none of which is drawn from a
    bounded set.
    """
    try:
        from src.mcp_handlers.decorators import (
            get_tool_definition,
            resolve_canonical_action_and_source,
        )

        canonical, action, source = resolve_canonical_action_and_source(
            tool_name, arguments
        )
        payload: Dict[str, str] = {}
        if canonical and canonical != tool_name:
            payload["canonical_tool"] = str(canonical)

        td = get_tool_definition(canonical) if canonical else None
        known = getattr(td, "known_actions", None) if td is not None else None

        if action:
            if known is not None:
                payload["action"] = action if action in known else _ACTION_UNLISTED
            elif td is None:
                # Unregistered name (an external plugin's router). We cannot
                # know its vocabulary, so we
                # record that a sub-action existed WITHOUT recording the
                # caller's string.
                payload["action"] = _ACTION_UNLISTED
            # td is registered but declares no vocabulary => single-purpose
            # tool that happened to receive a stray `action` kwarg. Record
            # nothing: "absence means no sub-action" stays true.
            if "action" in payload and source:
                payload["action_source"] = source

        # Second dispatch level, for a tool that has one. Written whether or
        # not an action resolved, because the selector is what chose the
        # handler: an action-less call is still attributable to one protocol.
        selector_field = _SECONDARY_SELECTOR_FIELDS.get(canonical or "")
        if selector_field and isinstance(arguments, dict):
            raw = arguments.get(selector_field)
            if raw:
                token = str(raw).strip().lower()
                allowed = _selector_vocabulary(canonical, selector_field)
                payload[selector_field] = (
                    token
                    if token in allowed
                    else _SELECTOR_UNLISTED.format(field=selector_field)
                )

        gateway = _ENTRY_GATEWAY.get()
        if gateway:
            payload["via"] = gateway

        return _sanitize_payload(payload)
    except Exception as e:  # pragma: no cover - telemetry must never break a tool
        logger.debug(f"tool_usage payload build failed (non-fatal): {e}")
        return None


def resolve_audit_agent_id(agent_id: Optional[str]) -> Optional[str]:
    """Fall back to the RESOLVED session binding when the request carried no agent_id.

    ``record_tool_usage``'s ``agent_id`` has always been purely request-side —
    ``arguments.get("agent_id")``. Identity actually lives in the contextvar the
    identity middleware sets (``update_context_agent_id``), so every call whose
    binding was resolved rather than passed audited as anonymous: `identity` is
    in ``_resolve_http_bound_agent``'s ``skip_tools`` and returns before
    injecting, and every ``pre_onboard`` read hits the #945 guard and returns
    ``None`` — 3,049 `identity` rows and 52,712 `list_agents` rows in 30 days,
    all with ``agent_id IS NULL``.

    Request-side ALWAYS wins (unchanged). The fallback reads
    ``get_context_resolved_agent_id``, NOT ``get_context_agent_id``. The
    generic slot can carry asserted values from request scaffolding or tests;
    REST now starts it empty (#1431), but the resolver-written marker remains
    the durable correctness condition and defense in depth. A UUID clamp alone
    would only make a forged value JOINABLE, which is worse than NULL.
    The UUID clamp is kept as a second belt so the fallback can still only
    ever contribute a joinable key. Never raises.
    """
    if agent_id:
        return agent_id
    try:
        from src.mcp_handlers.context import get_context_resolved_agent_id

        bound = get_context_resolved_agent_id()
    except Exception:  # pragma: no cover - observability must never break tools
        return agent_id
    return bound if _is_uuid_like(bound) else agent_id


def is_inferred_identity_refusal(error_type: Optional[str]) -> bool:
    """True when a call returned a strict ``identity_required`` refusal on a
    ``server_inferred`` binding so audit attribution must stay neutral.

    Centralized-gate refusals clear context and middleware handoff metadata
    before returning; handler-owned strict refusals (``process_agent_update``,
    gated ``knowledge`` writes) leave that metadata intact, so every transport
    recorder (MCP wrapper, REST direct/fallback, stdio, and local ``use_tool``)
    calls this single helper before attributing ``audit_agent_id``.
    """
    if error_type != "identity_required":
        return False
    try:
        from src.mcp_handlers.context import get_session_proof_origin

        return get_session_proof_origin() == "server_inferred"
    except Exception:  # pragma: no cover - observability must never break tools
        return False


def resolve_dispatch_bound_agent_id(arguments: Any) -> Optional[str]:
    """Read the dispatch middleware's RESOLVED binding out of the caller's dict.

    The MCP-protocol wrapper (``src/tool_registration.py``) has no other way
    to see who called. Two mechanisms hide the resolved identity from it:

    1. ``params_step.inject_identity`` carves out ``browsable_data_tools``,
       which CONTAINS ``dialectic`` — so it never writes
       ``arguments["agent_id"]`` for ``dialectic`` / ``request_review``, the
       one tool #1387 exists to ask about (and the same for
       ``knowledge(action=search)`` via ``knowledge_browsable_actions``).
    2. Handler-level resolution DOES set ``arguments["agent_id"]``
       (``require_agent_id``), but ``params_step.validate_params`` rebinds
       ``arguments = validated_dict`` — a NEW dict — so the handler's write
       lands in a copy the wrapper never sees.

    ``_attach_middleware_identity`` runs inside ``resolve_identity``, i.e.
    BEFORE that rebind, and writes into the caller's own dict, so
    ``_middleware_identity_result["agent_uuid"]`` survives in the wrapper's
    ``kwargs``. It is server-written, not caller-supplied: ``resolve_identity``
    opens with an unconditional ``_clear_middleware_identity(arguments)``.

    Use ONLY on a surface that runs the full ``dispatch_tool`` pipeline.
    ``execute_http_dispatch_fallback`` omits ``resolve_identity`` from its
    pre_steps, so on that path the key is never cleared and a REST caller
    could put one in the request body. Never raises.
    """
    try:
        if not isinstance(arguments, dict):
            return None
        identity = arguments.get("_middleware_identity_result")
        if not isinstance(identity, dict):
            return None
        bound = identity.get("agent_uuid")
        return str(bound) if _is_uuid_like(bound) else None
    except Exception as e:  # pragma: no cover - telemetry must never break a tool
        logger.debug(f"dispatch-bound agent_id resolve failed (non-fatal): {e}")
        return None


_UNSET = object()


def record_tool_usage(
    tool_name: str,
    agent_id: Optional[str],
    success: bool,
    error_type: Optional[str] = None,
    latency_ms: Optional[int] = None,
    session_id: Optional[str] = None,
    payload: Optional[Dict[str, str]] = None,
    audit_only: bool = False,
    *,
    audit_agent_id: Any = _UNSET,
    actor_verified: bool = False,
) -> None:
    """Record a tool call. Never raises — telemetry failure must not break the call.

    ``audit_only=True`` writes ``audit.tool_usage`` and NOTHING else — no
    JSONL row, no presence-lease refresh. It exists for surfaces this
    function was never wired to before (#1387 instrumented the MCP-protocol
    wrapper, which was Prometheus-only), so adding an audit row cannot
    silently change two OTHER systems:

    * the JSONL tracker is a behavioural-sensor INPUT, not a log —
      ``get_usage_stats(agent_id=..., window_hours=1)`` feeds
      ``compute_behavioral_sensor_eisv``, which has verdict authority.
      A whole transport appearing in it is a fleet-wide sensor change, not
      telemetry;
    * ``_schedule_presence_refresh`` writes an ``agent:/`` liveness lease.
      Widening WHICH TRANSPORTS refresh it is a presence change, and it is
      not one this PR measured (see the 2026-07-30 immortal-lease incident).

    Both are deliberate omissions, reversible in one keyword, and each is
    pinned by a test. The default is unchanged for every pre-existing
    caller (REST + stdio).

    ``audit_agent_id`` (optional keyword override) decouples DB caller
    attribution from ``agent_id`` (the request-side JSONL/presence value) so
    target/filter ``arguments['agent_id']`` values never attribute a call to
    the wrong actor in ``audit.tool_usage``. When ``actor_verified=True``
    and ``audit_agent_id`` is non-empty, ``payload['actor_source']`` is stamped
    ``'caller_bound'`` after sanitization.
    """
    # The JSONL sink and the presence lease deliberately key on the
    # REQUEST-side agent_id. The context fallback exists to make
    # `audit.tool_usage.agent_id` answerable (#1387) — it must not leak into
    # a behavioural-sensor input or a liveness claim, where newly-attributed
    # rows would turn a per-agent signal ON that was previously OFF.
    request_side_agent_id = agent_id
    resolved_audit_id = (
        resolve_audit_agent_id(agent_id)
        if audit_agent_id is _UNSET
        else audit_agent_id
    )
    sanitized_in = (
        {k: v for k, v in payload.items() if k != "actor_source"}
        if isinstance(payload, dict)
        else payload
    )
    payload = _sanitize_payload(sanitized_in)
    if actor_verified and resolved_audit_id:
        payload = {**(payload or {}), "actor_source": "caller_bound"}
    if not audit_only:
        try:
            from src.tool_usage_tracker import get_tool_usage_tracker
            get_tool_usage_tracker().log_tool_call(
                tool_name=tool_name, agent_id=request_side_agent_id,
                success=success, error_type=error_type,
            )
        except Exception as e:
            logger.debug(f"JSONL tool_usage log failed (non-fatal): {e}")

    try:
        from src.background_tasks import create_tracked_task
        from src.audit_db import append_tool_usage_async
        create_tracked_task(
            append_tool_usage_async(
                agent_id=resolved_audit_id,
                tool_name=tool_name,
                latency_ms=latency_ms,
                success=success,
                error_type=error_type,
                session_id=session_id,
                payload=payload,
            ),
            name="persist_tool_usage",
        )
    except RuntimeError:
        pass  # no running event loop (CLI / tests)
    except Exception as e:
        logger.debug(f"DB tool_usage persist failed (non-fatal): {e}")

    try:
        from src.checkin_experiment import note_dispatched_tool_exposure

        note_dispatched_tool_exposure(
            tool_name=tool_name,
            agent_id=resolved_audit_id,
            session_id=session_id,
            success=success,
            latency_ms=latency_ms,
        )
    except Exception as e:  # pragma: no cover - telemetry never breaks calls
        logger.debug(f"checkin experiment tool exposure failed (non-fatal): {e}")

    if not audit_only:
        _schedule_presence_refresh(
            tool_name=tool_name,
            agent_id=request_side_agent_id,
            success=success,
            session_id=session_id,
        )
