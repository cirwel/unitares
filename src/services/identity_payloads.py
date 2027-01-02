"""Transport-neutral payload builders for identity-related tools."""

from __future__ import annotations

from datetime import datetime
from collections.abc import Mapping
from typing import Any, Dict, Optional

from src.services.principal_rollup import lookup as _principal_lookup


S22_IDENTITY_RESPONSE_SCHEMA = "s22.identity_response.v1"


def _session_continuity_instruction(*, token_available: bool) -> str:
    """Describe the ordinary binding first and the proof-owned fallback second."""
    instruction = (
        "Use the active transport binding, or pass client_session_id explicitly "
        "on same-process calls when your adapter does not inject it automatically."
    )
    if token_available:
        instruction += (
            " If the transport cannot retain that binding, use "
            "identity(agent_uuid=..., continuity_token=..., resume=true) for an "
            "explicit same-live-process rebind; do not attach continuity_token "
            "to ordinary tool calls."
        )
    return instruction

_STRONG_IDENTITY_SOURCES = {
    "continuity_token",
    "client_session_id",
    "explicit_client_session_id",
    "explicit_client_session_id_scoped",
    "mcp_session_id",
    "x_session_id",
    "agent_uuid_direct",
    "agent_uuid_direct_fastpath",
    # X-Unitares-Operator bearer token, validated against the env allowlist
    # on every call (#425) — per-call proof; without this entry the read
    # path reported an operator-bound caller weak, with a how_to_strengthen
    # breadcrumb, while the write path scored the same binding strong (#1768).
    "operator_token",
}

_MEDIUM_IDENTITY_SOURCES = {
    "oauth_client_id",
    "x_client_id",
    "pinned_onboard_session",
    "context_mcp_session_id",
    "context_session_key",
}


def build_identity_response_data(
    *,
    agent_uuid: str,
    agent_id: str,
    display_name: Optional[str],
    client_session_id: str,
    continuity_source: Optional[str],
    continuity_support: Dict[str, Any],
    continuity_token: Optional[str],
    identity_status: str,
    model_type: Optional[str],
    resumed: Optional[bool],
    session_continuity: Optional[Dict[str, Any]],
    verbose: bool,
    identity_resolution_outcome: Optional[str] = None,
    provisional_lineage: bool = False,
    lineage_state: Optional[str] = None,
    client_hint: Optional[str] = None,
    proof_origin: Optional[str] = None,
) -> Dict[str, Any]:
    """Build the identity() response payload."""
    identity_context = build_identity_response_context(
        agent_uuid=agent_uuid,
        agent_id=agent_id,
        display_name=display_name,
        session_resolution_source=continuity_source,
        identity_status=identity_status,
        identity_resolution_outcome=identity_resolution_outcome,
        client_hint=client_hint,
        model_type=model_type,
        proof_origin=proof_origin,
    )
    response_data = {
        "uuid": agent_uuid,
        "agent_id": agent_id,
        "display_name": display_name,
        "client_session_id": client_session_id,
        "session_resolution_source": continuity_source,
        "continuity_token_supported": continuity_support.get("enabled", False),
        "identity_status": identity_status,
        "identity_context": identity_context,
        "identity_assurance": identity_context["identity_assurance"],
        "bound_identity": {
            "uuid": agent_uuid,
            "agent_id": agent_id,
            "display_name": display_name,
        },
    }
    # Derived principal (octopus) — "you are one instance of logical worker P".
    # Advisory/display-only, fail-open (absent for singletons or pre-reconcile);
    # NEVER a credential. See src/services/principal_rollup.py.
    _principal = _principal_lookup(agent_uuid)
    if _principal:
        response_data["principal"] = _principal
    if identity_resolution_outcome:
        response_data["identity_resolution_outcome"] = identity_resolution_outcome
    # R2 PR 3: surface persisted lineage flag at top level so callers
    # don't need a follow-up read to detect provisional edges. See
    # docs/ontology/r2-honest-memory-integration.md.
    response_data["provisional_lineage"] = bool(provisional_lineage)
    # R2 PR 3 council fix: surface response-facing lineage_state when
    # the caller has derived it (slow paths). Fast paths default to
    # None (field omitted) — surfacing a stale value would be worse
    # than absence.
    if lineage_state is not None:
        response_data["lineage_state"] = lineage_state
    # S1-a: surface ownership_proof_version at top level (see build_onboard_response_data).
    if continuity_support.get("ownership_proof_version") is not None:
        response_data["ownership_proof_version"] = continuity_support["ownership_proof_version"]
    if model_type:
        response_data["model_type"] = model_type
    if continuity_token:
        response_data["continuity_token"] = continuity_token
    if resumed is not None:
        response_data["resumed"] = resumed

    if verbose:
        from src.mcp_handlers.identity_bootstrap import SET_DISPLAY_NAME_CALL

        # Doctrine: `display_name` is cosmetic (name-claim resolution removed
        # 2026-04-17). KG queries key on `agent_id`; canonical identity is
        # `agent_uuid`. Do not fall back to display_name for any functional key.
        response_data["quick_reference"] = {
            "for_knowledge_graph": agent_id,
            "for_session_continuity": client_session_id,
            "for_internal_lookup": agent_uuid,
            "to_set_display_name": SET_DISPLAY_NAME_CALL,
        }
        if continuity_token:
            response_data["quick_reference"]["for_path0_ownership_proof"] = continuity_token

        response_data["session_continuity"] = dict(session_continuity or {})
        response_data["session_continuity"].setdefault(
            "client_session_id", client_session_id
        )
        response_data["session_continuity"]["instruction"] = (
            _session_continuity_instruction(
                token_available=bool(continuity_token)
            )
        )
        if continuity_token:
            response_data["session_continuity"]["continuity_token"] = continuity_token
        response_data["session_continuity"]["resolution_source"] = continuity_source
        response_data["session_continuity"]["token_support"] = continuity_support

    return response_data


def build_identity_diag_payload(
    *,
    agent_uuid: str,
    agent_id: str,
    display_name: Optional[str],
    client_session_id: Optional[str],
    continuity_source: Optional[str],
    continuity_support: Dict[str, Any],
    continuity_token: Optional[str],
    identity_status: str,
    identity_resolution_outcome: Optional[str] = None,
    provisional_lineage: bool = False,
    lineage_state: Optional[str] = None,
    client_hint: Optional[str] = None,
    model_type: Optional[str] = None,
    proof_origin: Optional[str] = None,
) -> Dict[str, Any]:
    """Build the lightweight identity diagnostic payload used by fast-return paths."""
    identity_context = build_identity_response_context(
        agent_uuid=agent_uuid,
        agent_id=agent_id,
        display_name=display_name,
        session_resolution_source=continuity_source,
        identity_status=identity_status,
        identity_resolution_outcome=identity_resolution_outcome,
        client_hint=client_hint,
        model_type=model_type,
        proof_origin=proof_origin,
    )
    payload = {
        "uuid": agent_uuid,
        "agent_id": agent_id,
        "display_name": display_name,
        "client_session_id": client_session_id,
        "session_resolution_source": continuity_source,
        "continuity_token_supported": continuity_support.get("enabled", False),
        "identity_status": identity_status,
        "identity_context": identity_context,
        "identity_assurance": identity_context["identity_assurance"],
        "bound_identity": {
            "uuid": agent_uuid,
            "agent_id": agent_id,
            "display_name": display_name,
        },
    }
    # Derived principal (octopus) — "you are one instance of logical worker P".
    # Advisory/display-only, fail-open (absent for singletons or pre-reconcile);
    # NEVER a credential. See src/services/principal_rollup.py.
    _principal = _principal_lookup(agent_uuid)
    if _principal:
        payload["principal"] = _principal
    if identity_resolution_outcome:
        payload["identity_resolution_outcome"] = identity_resolution_outcome
    # R2 PR 3: persisted-lineage flag (see build_identity_response_data).
    payload["provisional_lineage"] = bool(provisional_lineage)
    # R2 PR 3 council fix: surface lineage_state on diag payloads when
    # the caller derived it. Fast paths (monitor cache, archived
    # warning) leave it None — they don't read the row.
    if lineage_state is not None:
        payload["lineage_state"] = lineage_state
    if continuity_token:
        payload["continuity_token"] = continuity_token
    return payload


def label_source_for(
    label: Optional[str],
    *,
    public_agent_id: Optional[str],
    structured_id: Optional[str],
    auto_label: Optional[str] = None,
    has_public_handle: bool = False,
) -> str:
    """Where a displayed label came from: ``claimed``, ``auto`` or ``uuid``.

    Identity invariant: the name is cosmetic. This field says only whether
    the agent (or someone naming it) chose the label, or the server did.

    - ``claimed``: a label the server did not derive. Caller-supplied names
      (start_session(name=...), identity(name=...)) land here, including one
      renamed ``{name}_{uuid8}`` by a label collision.
    - ``auto``: the label equals the public handle, the structured id, or a
      label the server assigned (``auto_label``: the mint's [AUTO_NAME] label
      such as ``claude_code-opus_1856bb5c``, or the ``Agent_<uuid8>`` name a
      knowledge write gives an agent with no meaningful label); or there is
      no label and a public handle is displayed instead.
    - ``uuid``: nothing to display but the uuid.

    The server-assigned label cannot be recognised by its shape: a claimed
    name that collides is renamed to the same ``<name>_<uuid8>`` form. The
    mint records the label it chose (``auto_label``) and the label is
    server-assigned exactly while it still equals that record. Agents minted
    without the record keep the older reading, which calls such a label
    ``claimed``.
    """
    if label and label not in (public_agent_id, structured_id) and label != auto_label:
        return "claimed"
    if label or has_public_handle:
        return "auto"
    return "uuid"


def build_identity_signature_payload(
    *,
    agent_uuid: Optional[str],
    agent_id: Optional[str],
    display_name: Optional[str],
    label_source: Optional[str] = None,
    session_resolution_source: Optional[str] = None,
    identity_status: Optional[str] = None,
    identity_resolution_outcome: Optional[str] = None,
    client_hint: Optional[str] = None,
    model_type: Optional[str] = None,
    proof_origin: Optional[str] = None,
    was_archived: bool = False,
) -> Dict[str, Any]:
    """Build the shared caller ``agent_signature`` identity envelope.

    This is the compact form of ``s22.identity_response.v1`` used by generic
    success responses. The invariant is the same as identity()/onboard():
    ``uuid`` is the registry key, ``agent_id`` is the public structured handle,
    and ``display_name`` is cosmetic. A claimed label must never be placed in a
    field named ``agent_id``.
    """
    if not agent_uuid:
        return {"uuid": None}

    public_handle = _normalize_optional_text(agent_id)
    label = _normalize_optional_text(display_name)

    payload: Dict[str, Any] = {"uuid": agent_uuid}
    if public_handle:
        payload["agent_id"] = public_handle
        # Compatibility alias for older clients that learned the pre-S22
        # ``structured_agent_id`` field from agent_signature. It must mirror
        # ``agent_id`` exactly so there is only one public handle value.
        payload["structured_agent_id"] = public_handle
    if label:
        payload["display_name"] = label
    if label_source:
        payload["label_source"] = label_source

    if public_handle:
        identity_context = build_identity_response_context(
            agent_uuid=agent_uuid,
            agent_id=public_handle,
            display_name=label,
            session_resolution_source=session_resolution_source,
            identity_status=identity_status,
            identity_resolution_outcome=identity_resolution_outcome,
            was_archived=was_archived,
            client_hint=client_hint,
            model_type=model_type,
            proof_origin=proof_origin,
            # This envelope is attached to every response, including plain
            # validation errors, and no response_mode reaches the error path.
            # The provenance record is the bulk of it and restates harness
            # context the caller itself supplied. In the full record the flat
            # harness fields beside it survive and a rejected value keeps the
            # whole record; a routine signature drops harness_context entirely
            # (below).
            provenance_detail=False,
        )
        # One assurance block per response, not two. It was emitted both
        # nested here and mirrored at the top of the signature, and
        # _neutral_denial_signature (response_base.py) reads the top-level
        # one, so that is the copy that stays.
        identity_context.pop("identity_assurance", None)
        identity_assurance = _identity_assurance_from_source(
            _normalize_source(session_resolution_source),
            proof_origin,
        )
        if _signature_is_routine(identity_assurance, identity_context):
            # The normal case: a caller-proven strong binding with nothing
            # rejected and no discontinuity. The registry/public_handle/label
            # blocks restate the flat fields above, and harness_context restates
            # the harness and model the caller itself declared, on every
            # response the caller makes, so they are left out. The role declarations stay, and the
            # plugin's identity-contract auditor requires `schema` and
            # `agent_id_is`. continuity_claim stays too: it is computed per
            # call and is the tell for a discontinuity. Anything abnormal keeps
            # the full record.
            identity_context = {
                key: identity_context[key]
                for key in (
                    "schema",
                    "identity_is",
                    "label_is",
                    "agent_id_is",
                    "harness_is",
                    "continuity_claim",
                )
                if key in identity_context
            }
            identity_context["detail"] = "compact"
            identity_assurance = {
                key: identity_assurance[key]
                for key in ("tier", "caller_proven", "proof_origin", "session_source")
                if key in identity_assurance
            }
        payload["identity_context"] = identity_context
        payload["identity_assurance"] = identity_assurance

    return payload


# Continuity claims a caller-proven strong binding produces in normal use.
# Anything else is a discontinuity worth the full record.
# A UUID-direct resume is left out on purpose: a UUID is a copyable string that
# appears in shared memory and logs, yet that route scores strong.
_ROUTINE_CONTINUITY_CLAIMS = frozenset({
    "resumed_by_explicit_session",
    "resumed_by_continuity_token",
    "resumed_archived_identity_reactivated",
    "fresh_uuid_minted_by_force_new",
    "fresh_uuid_minted",
})


def _signature_is_routine(
    identity_assurance: Mapping[str, Any],
    identity_context: Mapping[str, Any],
) -> bool:
    """True when a signature has nothing to explain.

    A caller-proven strong binding is the expected state. A weak, medium or
    server-inferred binding is not, and a rejected runtime-provenance value
    (#1872) is diagnostic, so either keeps the full record. So does a
    continuity_claim outside the explicit-session, continuity-token, archive
    reactivation and fresh-mint allowlist. The production signature caller
    supplies neither identity status nor resolution outcome, so its claims describe the binding
    source; the broader check remains fail-closed for callers that do supply
    those fields.
    """
    if identity_context.get("continuity_claim") not in _ROUTINE_CONTINUITY_CLAIMS:
        return False
    if identity_assurance.get("tier") != "strong":
        return False
    if identity_assurance.get("caller_proven") is not True:
        return False
    harness = identity_context.get("harness_context")
    provenance = harness.get("runtime_provenance") if isinstance(harness, Mapping) else None
    if not isinstance(provenance, Mapping):
        return True
    # provenance_detail=False inlines the full record only for a rejected value.
    return provenance.get("detail") == "omitted" or provenance.get("available") is False


def build_onboard_response_data(
    *,
    agent_uuid: str,
    response_agent_id: str,
    agent_label: Optional[str],
    stable_session_id: str,
    is_new: bool,
    force_new: bool,
    client_hint: str,
    was_archived: bool,
    restored_status: str = "active",
    reactivation_superseded: bool = False,
    trajectory_result: Optional[dict],
    parent_agent_id: Optional[str],
    thread_context: Optional[dict],
    verbose: bool,
    continuity_source: Optional[str],
    continuity_support: Dict[str, Any],
    continuity_token: Optional[str],
    system_activity: Optional[dict],
    tool_mode_info: Optional[dict],
    identity_resolution_outcome: Optional[str] = None,
    lineage_state: Optional[str] = None,
    provisional_lineage: bool = False,
    proof_origin: Optional[str] = None,
    response_mode: str = "full",
    model_type: Optional[str] = None,
    runtime_provenance: Optional[Mapping[str, Any]] = None,
    onboard_origin: Optional[str] = None,
    onboard_origin_basis: Optional[str] = None,
) -> dict:
    """Build the onboard() response payload.

    `response_mode` controls verbosity of the identity envelope (#734):

    - ``"full"`` (default) returns the complete identity ontology —
      `identity_context` with its nested registry/public_handle/label/
      harness_context blocks, plus a top-level `identity_assurance` mirror.
      Preserved byte-compatibly for existing consumers (dashboard, plugin).
    - ``"minimal"`` returns a lean payload: uuid, agent_id, session id, the
      single `identity_assurance` block, the resolution verdict, lineage
      flags, and a `next_step` hint — dropping the nested ontology and the
      `verbose` extras. Use this when the caller just needs "who am I and is
      my binding trustworthy" without the full self-description.
    """
    auto_resumed = was_archived and not reactivation_superseded and restored_status == "active"
    identity_status = "created" if is_new else "resumed"
    if was_archived:
        identity_status = "reactivated" if auto_resumed else restored_status
    identity_context = build_identity_response_context(
        agent_uuid=agent_uuid,
        agent_id=response_agent_id,
        display_name=agent_label,
        session_resolution_source=continuity_source,
        was_archived=was_archived,
        identity_status=identity_status,
        identity_resolution_outcome=identity_resolution_outcome,
        client_hint=client_hint,
        model_type=model_type,
        runtime_provenance=runtime_provenance,
        proof_origin=proof_origin,
    )
    # A freshly minted identity resolves its own onboard call weakly because
    # there was no prior proof to present. Reframe that as the expected baseline
    # and lead with the normal client_session_id path. The signed token remains
    # available for an explicit proof-owned rebind, not routine call threading.
    _fresh_mint = bool(is_new or force_new)
    _assurance = identity_context.get("identity_assurance")
    if _fresh_mint and isinstance(_assurance, dict) and _assurance.get("tier") != "strong":
        _assurance["baseline"] = "fresh_identity"
        _assurance["baseline_note"] = (
            "Expected baseline for a just-minted identity — not a deficiency. "
            "The tier describes this minting call only. Use the returned "
            "client_session_id on the next call; adapters may inject it "
            "automatically. check_working_state(client_session_id=...) "
            "returning your uuid as agent_uuid confirms the threading."
        )
        _assurance["how_to_strengthen"] = _how_to_strengthen(
            _assurance.get("tier", "weak"),
            str(continuity_source or "unknown"),
            proof_origin,
        )

    ownership_proof = {"client_session_id": stable_session_id}
    next_step = (
        "Call process_agent_update with response_text describing your work and "
        "the returned client_session_id; adapters may inject it automatically."
    )
    if continuity_token:
        next_step += (
            " Reserve continuity_token for an explicit "
            "identity(agent_uuid=..., continuity_token=..., resume=true) rebind, "
            "not ordinary tool calls."
        )
    next_calls = [
        {
            "tool": "process_agent_update",
            "why": "Log your work. Call after completing tasks.",
            "args_min": {"response_text": "...", "complexity": 0.5},
            "args_full": {
                **ownership_proof,
                "response_text": "Summary of what you did",
                "complexity": 0.5,
                "confidence": 0.8,
            },
        },
        {
            "tool": "get_governance_metrics",
            "why": "Check your state (energy, coherence, etc.)",
            "args_min": {},
            "args_full": {**ownership_proof},
        },
        {
            "tool": "identity",
            "why": "Rename yourself or check identity later",
            "args_min": {},
            "args_full": {**ownership_proof, "name": "YourName"},
        },
    ]
    client_tips = {
        "chatgpt": "ChatGPT loses session state. ALWAYS include client_session_id in every call.",
        "cursor": "Cursor maintains sessions well. client_session_id optional but recommended.",
        "claude_code": "Claude Code CLI maintains sessions via the governance hook chain. client_session_id optional.",
        "claude_desktop": "Claude Desktop has stable sessions. client_session_id optional.",
        "claude": "Anthropic-family client. For best continuity, include client_session_id in all tool calls.",
        "unknown": "For best session continuity, include client_session_id in all tool calls.",
    }

    friendly_name = agent_label or response_agent_id
    if was_archived and not auto_resumed:
        if reactivation_superseded:
            welcome_message = (
                f"A later lifecycle change superseded the reactivation of '{friendly_name}'. "
                f"The identity is now {restored_status}."
            )
        else:
            welcome_message = f"Restored '{friendly_name}' from archive. The identity is still {restored_status}."
        if restored_status == "paused":
            welcome_message += " Call self_recovery(action='check') to check recovery eligibility."
        welcome = f"{welcome_message} Session: `{stable_session_id}`."
    elif thread_context:
        if thread_context["is_root"]:
            welcome = (
                f"Your session ID is `{stable_session_id}`. "
                f"You are node 1 in thread {thread_context['thread_id'][:12]}."
            )
        else:
            pred = thread_context.get("predecessor")
            pred_desc = f" (position {pred['position']})" if pred and pred.get("position") else ""
            # Only a lineage fork has a predecessor; an earlier node that
            # merely shares the thread is a co-located sibling. A lineage
            # spawn_reason with no parent (or a rejected one) still sets
            # identity_lineage_fork, so the flag is overruled only by positive
            # evidence of no edge. Not by a missing parent_agent_id: a resume
            # passes the request's parent (None) while thread_context was
            # built from the stored one.
            no_edge = parent_agent_id is None and (
                lineage_state == "no_lineage_declared"
                or (isinstance(lineage_state, str) and lineage_state.startswith("rejected"))
            )
            pred_sentence = (
                f"A predecessor exists{pred_desc}."
                if thread_context.get("identity_lineage_fork") and not no_edge
                else f"An earlier node exists in this thread{pred_desc}; "
                "sharing a thread does not make it your predecessor."
            )
            welcome = (
                f"Your session ID is `{stable_session_id}`. "
                f"You are node {thread_context['position']} in thread {thread_context['thread_id'][:12]}. "
                f"{pred_sentence}"
            )
        welcome_message = thread_context["honest_message"]
    elif is_new:
        welcome = (
            f"Welcome! Your identity is created (session `{stable_session_id}`). "
            "Use this client_session_id on same-process calls when your adapter "
            "does not inject it automatically."
        )
        welcome_message = "Your identity is created. Use the templates below to get started."
    elif was_archived:
        welcome = f"Reactivated '{friendly_name}'. Session: `{stable_session_id}`."
        welcome_message = (
            f"Your agent was archived and has been reactivated with the same identity. "
            f"Pass `client_session_id: \"{stable_session_id}\"` in all tool calls for attribution."
        )
    else:
        welcome = f"Resumed identity '{friendly_name}'. Session: `{stable_session_id}`."
        welcome_message = (
            "Existing identity reused. "
            f"Pass `client_session_id: \"{stable_session_id}\"` in all tool calls for consistent attribution."
        )

    if response_mode == "minimal":
        # #734: lean envelope — one assurance block, no nested ontology,
        # no verbose extras. Functional fields (continuity_token, lineage
        # flags, thread/predecessor context) are kept because downstream
        # gates and callers derive from them; the self-description is dropped.
        minimal: dict = {
            "success": True,
            "welcome": welcome,
            "uuid": agent_uuid,
            "agent_id": response_agent_id,
            "display_name": agent_label,
            "is_new": is_new,
            "client_session_id": stable_session_id,
            "identity_assurance": identity_context["identity_assurance"],
            "next_step": next_step,
            "provisional_lineage": bool(provisional_lineage),
            "response_mode": "minimal",
        }
        if identity_resolution_outcome:
            minimal["identity_resolution_outcome"] = identity_resolution_outcome
        if onboard_origin is not None:
            minimal["onboard_origin"] = onboard_origin
        if onboard_origin_basis is not None:
            minimal["onboard_origin_basis"] = onboard_origin_basis
        if lineage_state is not None:
            minimal["lineage_state"] = lineage_state
        if continuity_token:
            minimal["continuity_token"] = continuity_token
        if thread_context:
            minimal["thread_context"] = thread_context
        if was_archived:
            minimal["auto_resumed"] = auto_resumed
            minimal["previous_status"] = "archived"
        trajectory_block = _build_trajectory_block(trajectory_result)
        if trajectory_block is not None:
            minimal["trajectory"] = trajectory_block
        # Derived principal (octopus) — advisory/display-only, fail-open, never
        # a credential. Absent for singletons / pre-reconcile.
        _principal = _principal_lookup(agent_uuid)
        if _principal:
            minimal["principal"] = _principal
        return minimal

    result = {
        "success": True,
        "welcome": welcome,
        "uuid": agent_uuid,
        "agent_id": response_agent_id,
        "display_name": agent_label,
        "is_new": is_new,
        "client_session_id": stable_session_id,
        "session_resolution_source": continuity_source,
        "continuity_token_supported": continuity_support.get("enabled", False),
        "identity_context": identity_context,
        "identity_assurance": identity_context["identity_assurance"],
        "date_context": {"date": datetime.now().strftime("%Y-%m-%d"), "source": "mcp-server"},
        "next_step": next_step,
    }
    if identity_resolution_outcome:
        result["identity_resolution_outcome"] = identity_resolution_outcome
    if onboard_origin is not None:
        result["onboard_origin"] = onboard_origin
    if onboard_origin_basis is not None:
        result["onboard_origin_basis"] = onboard_origin_basis
    # S1-a (2026-04-24): surface ownership_proof_version at top level so log
    # consumers and dashboards don't have to dig into the token payload or
 # rely on verbose=True.
    if continuity_support.get("ownership_proof_version") is not None:
        result["ownership_proof_version"] = continuity_support["ownership_proof_version"]
    # R2 PR 3 (2026-05-04): surface honest-memory lineage state at top
    # level. `lineage_state` ∈ {"provisional", "rejected_cross_role",
    # "no_lineage_declared", None}; `provisional_lineage` mirrors the
    # storage column so downstream gates (trust-tier, KG provenance,
    # R3 baselines) can be derived from the response without a follow-up
 # query. .
    if lineage_state is not None:
        result["lineage_state"] = lineage_state
    result["provisional_lineage"] = bool(provisional_lineage)

    if verbose:
        result["welcome_message"] = welcome_message
        result["force_new_applied"] = force_new
        result["session_continuity"] = {
            "client_session_id": stable_session_id,
            "instruction": _session_continuity_instruction(
                token_available=bool(continuity_token)
            ),
            "tip": client_tips.get(client_hint, client_tips["unknown"]),
            "resolution_source": continuity_source,
            "token_support": continuity_support,
        }
        if not was_archived or auto_resumed:
            result["next_calls_ref"] = "unitares://skill#workflow"
            result["next_calls"] = next_calls
        if system_activity is not None:
            result["system_activity"] = system_activity
        result["skill_resource"] = {
            "uri": "unitares://skill",
            "tip": "Read this MCP resource for full framework orientation instead of calling list_tools/describe_tool",
        }

    if thread_context:
        result["thread_context"] = thread_context
    if continuity_token:
        result["continuity_token"] = continuity_token
        if "session_continuity" in result:
            result["session_continuity"]["continuity_token"] = continuity_token
            result["session_continuity"]["instruction"] = (
                _session_continuity_instruction(token_available=True)
            )

    if verbose:
        if tool_mode_info:
            result["tool_mode"] = tool_mode_info
        if is_new or force_new:
            result["workflow"] = {
                "step_1": "Copy client_session_id from above",
                "step_2": "Do your work",
                "step_3": "Call process_agent_update with response_text describing what you did",
                "loop": "Repeat steps 2-3. Check metrics with get_governance_metrics when curious.",
            }

    if parent_agent_id and not force_new:
        result["predecessor"] = {
            "uuid": parent_agent_id,
            "note": "Lineage record only; no state was inherited.",
        }

    if was_archived:
        result["auto_resumed"] = auto_resumed
        result["previous_status"] = "archived"

    trajectory_block = _build_trajectory_block(trajectory_result)
    if trajectory_block is not None:
        result["trajectory"] = trajectory_block

    return result


def _build_trajectory_block(trajectory_result: Optional[dict]) -> Optional[dict]:
    """Build the onboard `trajectory` block (genesis + glossary trust_tier).

    Shared by the minimal and full onboard envelopes so the genesis/trust-tier
    info an agent sees once at onboard stays identical across modes (#734).
    Returns ``None`` when there is no trajectory result to surface.
    """
    if not trajectory_result:
        return None
    from src.governance_glossary import explain_trust_tier
    block = dict(trajectory_result)
    # #428: glossary-sourced trust_tier with meaning + criteria.
    # Preserves prior {tier, name, reason} shape and adds the explanation.
    block["trust_tier"] = explain_trust_tier({
        "tier": 1,
        "name": "emerging",
        "reason": "Genesis stored at onboard. Identity will mature with behavioral consistency.",
    })
    return block


def build_identity_response_context(
    *,
    agent_uuid: str,
    agent_id: str,
    display_name: Optional[str],
    session_resolution_source: Optional[str],
    identity_status: Optional[str],
    identity_resolution_outcome: Optional[str] = None,
    client_hint: Optional[str] = None,
    model_type: Optional[str] = None,
    runtime_provenance: Optional[Mapping[str, Any]] = None,
    proof_origin: Optional[str] = None,
    provenance_detail: bool = True,
    was_archived: bool = False,
) -> Dict[str, Any]:
    """Build S22 response annotation for identity/onboard payloads.

    This is response-shape metadata, not an authentication decision. It makes
    the ontology explicit for clients: UUID is the registry anchor; agent_id
    is a public/structured handle in identity responses; display_name is
    social/cosmetic; harness/model context is descriptive; assurance is the
    strength of the session-resolution signal.

    ``provenance_detail=False`` drops the field-by-field ``runtime_provenance``
    record, keeping the flat ``harness_type``/``harness_version``/``model``/
    ``model_provider`` fields beside it. It exists for the ``agent_signature``
    envelope, which rides on every response -- successes and validation errors
    alike -- where the record is the bulk of the payload and restates context
    the caller supplied. A rejection reason is never dropped: #1872 preserved
    those deliberately, so ``has_rejected_value`` keeps the full record
    regardless of this flag.

    This builder always emits the full ontology: ``agent_id_is``, which the
    plugin's identity-contract auditor requires, and the
    registry/public_handle/label blocks it cross-checks the flat fields
    against. ``build_identity_signature_payload`` then compacts a routine
    (caller-proven strong, continuous) signature to the role declarations and
    marks it ``detail: "compact"``.
    """
    source_key = _normalize_source(session_resolution_source)
    identity_assurance = _identity_assurance_from_source(source_key, proof_origin)
    continuity_claim = _continuity_claim(
        source_key,
        was_archived=was_archived,
        identity_status=identity_status,
        identity_resolution_outcome=identity_resolution_outcome,
    )

    from src.model_harness_provenance import (
        build_runtime_provenance_from_values,
        normalize_persisted_runtime_provenance,
    )

    if isinstance(runtime_provenance, Mapping):
        runtime_context = normalize_persisted_runtime_provenance(runtime_provenance)
    else:
        runtime_context = build_runtime_provenance_from_values(
            model_identifier=model_type,
            model_source="caller_declared" if model_type else "unavailable",
            model_exact=False,
            model_channel="identity_argument" if model_type else "none",
            harness_type=client_hint,
            harness_type_source=(
                "caller_declared" if client_hint else "unavailable"
            ),
        )
    model_context = runtime_context["model"]
    harness_context = runtime_context["harness"]
    adapter_context = runtime_context.get("adapter") or {}
    # "not_exposed" means the caller never sent a value -- genuinely nothing
    # to show. Any other _safe_identifier reason (redacted_sensitive_value,
    # value_too_long, invalid_identifier_format, ...) means something WAS
    # sent and got rejected; that reason is itself useful diagnostic
    # information and must not be collapsed away as if nothing happened.
    rejection_reasons = (
        model_context.get("missing_reason"),
        model_context.get("provider_missing_reason"),
        harness_context.get("missing_reason"),
        harness_context.get("version_missing_reason"),
        adapter_context.get("missing_reason"),
        adapter_context.get("version_missing_reason"),
    )
    has_rejected_value = any(
        reason is not None and reason != "not_exposed"
        for reason in rejection_reasons
    )
    runtime_provenance_informative = has_rejected_value or any(
        [
            model_context.get("identifier"),
            model_context.get("provider"),
            harness_context.get("type"),
            harness_context.get("version"),
            adapter_context.get("type"),
            adapter_context.get("version"),
        ]
    )
    runtime_provenance_field = (
        runtime_context
        if runtime_provenance_informative
        and (provenance_detail or has_rejected_value)
        else {
            "schema": runtime_context.get("schema"),
            "record_status": runtime_context.get("record_status"),
            **(
                {
                    "available": False,
                    "note": (
                        "No model/harness/adapter identifier was reported for "
                        "this call; full field-by-field detail omitted."
                    ),
                }
                if not runtime_provenance_informative
                # "nothing was reported" and "something was reported but is not
                # inlined here" are different states and must not share a flag.
                # Saying available=False for the second would be the response
                # failing toward a wrong label rather than toward "unknown".
                else {
                    "detail": "omitted",
                    "note": (
                        "Field-by-field provenance omitted from this envelope; "
                        "the flat harness/model fields beside it are unchanged."
                    ),
                }
            ),
        }
    )

    context = {
        "schema": S22_IDENTITY_RESPONSE_SCHEMA,
        "identity_is": "uuid",
        "label_is": "social_or_cosmetic",
        "agent_id_is": "public_structured_handle",
        "harness_is": "context_not_identity_proof",
        "continuity_claim": continuity_claim,
        "identity_assurance": identity_assurance,
        "registry": {
            "uuid": agent_uuid,
            "role": "registry_anchor",
            "is_identity_key": True,
        },
        "public_handle": {
            "agent_id": agent_id,
            "role": "public_structured_handle",
            "is_identity_key": False,
        },
        "label": {
            "display_name": display_name,
            "role": "social_or_cosmetic",
            "is_identity_key": False,
        },
        "harness_context": {
            "harness_type": harness_context["type"] or "unknown",
            "harness_version": harness_context["version"],
            "model": model_context["identifier"],
            "model_provider": model_context["provider"],
            "runtime_provenance": runtime_provenance_field,
            "role": "descriptive_context",
            "is_identity_proof": False,
            "is_verdict_authority": False,
            "is_policy_dispatch_key": False,
        },
    }
    if identity_status:
        context["identity_status"] = identity_status
    if identity_resolution_outcome:
        context["identity_resolution_outcome"] = identity_resolution_outcome
    return context


_STICKY_CACHE_PREFIX = "sticky_cache:"
_DECAY_BY_ONE = {"strong": "medium", "medium": "weak"}
_TIER_PAYLOADS = {
    "strong": (1.0, "cryptographic, explicit stable session, or direct UUID proof path"),
    "medium": (0.7, "session continuity source with weaker explicit proof"),
    "weak": (0.35, "heuristic, fallback, or unknown session source"),
}


def _tier_for_source(source_key: str) -> str:
    if source_key in _STRONG_IDENTITY_SOURCES:
        return "strong"
    if source_key in _MEDIUM_IDENTITY_SOURCES:
        return "medium"
    return "weak"


def _how_to_strengthen(
    tier: str,
    source_key: str,
    proof_origin: Optional[str],
) -> Optional[str]:
    """One-line breadcrumb telling the agent how to reach a higher tier (#732).

    Surfaces the *transition*, not just the state: a `weak`/`medium` binding
    already carries the `reason` for being where it is, but nothing told the
    agent what to do about it. Returns ``None`` for `strong` (no action
    needed) so the assurance block stays lean (#734). Mirrored in
    `mcp_handlers/updates/phases.py` so the read- and write-path assurance
    blocks agree.

    The normal path is an active transport binding or explicit
    `client_session_id`; adapters should inject it automatically. A
    `continuity_token` is mentioned only as an explicit same-live-process
    identity rebind fallback, never as a field to attach to every tool call.
    """
    if tier == "strong":
        return None
    if proof_origin == "server_inferred":
        prefix = "binding was server-inferred (not caller-proven); "
    elif tier == "medium":
        prefix = "to strengthen this medium-assurance binding, "
    else:
        prefix = "to strengthen this weak binding, "
    return (
        prefix
        + "pass the client_session_id returned by start_session explicitly on "
        "the next call; adapters may inject it automatically. If this transport "
        "cannot retain that binding, use identity(agent_uuid=..., "
        "continuity_token=..., resume=true) as an explicit same-live-process "
        "rebind and pass the client_session_id it returns, instead of "
        "attaching continuity_token to ordinary tool calls"
    )


def _identity_assurance_from_source(
    source_key: str,
    proof_origin: Optional[str] = None,
) -> Dict[str, Any]:
    """Compute assurance tier from a session-resolution source.

    Recognizes the S3 `sticky_cache:<original>` envelope: the original
    proof source is mapped to its tier, then decayed one step
    (strong→medium, medium→weak, weak→weak). Mirrors the same logic in
    `mcp_handlers/updates/phases.py:_compute_identity_assurance` so the
    identity() response and update-path tier stay consistent.

    `proof_origin` ('caller_asserted' | 'server_inferred' | None) is
    authoritative over the source label (#679). A server-inferred binding
    (transport-injected CSID, fingerprint pin, context fallback) is NEVER
    strong, no matter what source label resolution stamped on it — this is
    what closes the laundering path where an injected `ip_ua_fingerprint`
    wore the `explicit_client_session_id` label and was reported strong/1.0.
    `None` (unknown origin) leaves the tier unchanged so legacy callers that
    don't thread provenance keep today's behavior (fail-open), exactly like
    the write-path `_compute_identity_assurance`.
    """
    if proof_origin == "server_inferred":
        # Authoritative downgrade — a server-guessed binding is weak proof no
        # matter what source label resolution stamped on it (#679).
        tier = "weak"
        score, _ = _TIER_PAYLOADS[tier]
        reason = f"server-inferred binding ('{source_key}'); not caller-proven"
        caller_proven = False
        resolved_origin = proof_origin
    else:
        caller_proven = (proof_origin == "caller_asserted")
        resolved_origin = proof_origin or "unknown"
        if source_key.startswith(_STICKY_CACHE_PREFIX):
            original_key = source_key[len(_STICKY_CACHE_PREFIX):] or "unknown"
            original_tier = _tier_for_source(original_key)
            tier = _DECAY_BY_ONE.get(original_tier, original_tier)
            score, _ = _TIER_PAYLOADS[tier]
            if original_tier == tier:
                reason = (
                    f"cache hit; original proof '{original_key}' was {original_tier} "
                    "(no further decay)"
                )
            else:
                reason = (
                    f"cache hit; original proof '{original_key}' was {original_tier}, "
                    f"decayed one tier to {tier} for per-call proof absence"
                )
        else:
            tier = _tier_for_source(source_key)
            score, reason = _TIER_PAYLOADS[tier]

    assurance: Dict[str, Any] = {
        "tier": tier,
        "score": score,
        "session_source": source_key,
        "trajectory_confidence": None,
        "reason": reason,
        "caller_proven": caller_proven,
        "proof_origin": resolved_origin,
    }
    hint = _how_to_strengthen(tier, source_key, proof_origin)
    if hint:
        assurance["how_to_strengthen"] = hint
    return assurance


def identity_assurance_from_source(
    source_key: str,
    proof_origin: Optional[str] = None,
) -> Dict[str, Any]:
    """Compute assurance tier from a session-resolution source."""
    return _identity_assurance_from_source(source_key, proof_origin)


def _continuity_claim(
    source_key: str,
    *,
    identity_status: Optional[str],
    identity_resolution_outcome: Optional[str],
    was_archived: bool = False,
) -> str:
    outcome = _normalize_source(identity_resolution_outcome)
    status = _normalize_source(identity_status)
    if outcome == "minted_after_resume_miss":
        return "fresh_uuid_minted_after_resume_miss"
    if outcome == "minted_force_new":
        return "fresh_uuid_minted_by_force_new"
    if outcome == "minted_fresh" or status == "created":
        return "fresh_uuid_minted"
    if source_key == "continuity_token":
        return "resumed_by_continuity_token"
    if source_key in {"agent_uuid_direct", "agent_uuid_direct_fastpath"}:
        return source_key.replace("agent_uuid", "resumed_by_uuid")
    if source_key in {
        "client_session_id",
        "explicit_client_session_id",
        "explicit_client_session_id_scoped",
    }:
        return "resumed_by_explicit_session"
    if source_key in {"mcp_session_id", "x_session_id", "oauth_client_id", "x_client_id"}:
        return "resumed_by_transport_session"
    if source_key == "pinned_onboard_session":
        return "resumed_by_recent_onboard_pin"
    if status == "reactivated" or was_archived:
        return "resumed_archived_identity_reactivated"
    if status == "resumed":
        return "resumed_source_unknown"
    return "heuristic_or_fallback_resolution"


def _normalize_source(value: Optional[str]) -> str:
    text = _normalize_optional_text(value)
    return text.lower() if text else "unknown"


def normalize_source(value: Optional[str]) -> str:
    """Normalize a session or identity resolution source label."""
    return _normalize_source(value)


def _normalize_optional_text(value: Optional[str]) -> Optional[str]:
    if value is None:
        return None
    text = str(value).strip()
    return text or None
