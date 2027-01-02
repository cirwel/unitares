"""Identity-bootstrap policy helpers for #425.

Centralizes the STRICT_IDENTITY_REQUIRED env-flag check so every auto-mint
path checks the same gate the same way. Without this, the gate drifts
(one path checks "true", another "1", another normalizes case differently)
and the rollout becomes a per-path negotiation instead of a single switch.
"""

from __future__ import annotations

import asyncio
import logging
import os

from src.tool_call_sets import call_set

logger = logging.getLogger(__name__)


_FALSY = frozenset({"0", "false", "no", "off"})


def is_strict_identity_required() -> bool:
    """True unless STRICT_IDENTITY_REQUIRED explicitly turns strict identity off.

    Strict identity is the default. Only "0", "false", "no" or "off"
    (case-insensitive) disable it; unset, empty and any other value keep it on,
    so a typo fails closed rather than opening every auto-mint path.

    When True, all auto-mint paths MUST refuse-or-skip rather than create
    an ephemeral identity. See CLAUDE.md "STRICT_IDENTITY_REQUIRED (#425
    staged rollout)" for the contract and rollout sequence.
    """
    raw = os.getenv("STRICT_IDENTITY_REQUIRED", "").strip().lower()
    return raw not in _FALSY


_DEFAULT_REFUSAL_HINT = (
    "This tool works once you have a governance identity — call onboard() to "
    "mint one and it's yours to use. If you're continuing work handed off from "
    "an exited session, pass parent_agent_id to declare lineage; otherwise "
    "pass force_new=true for a fresh identity."
)
_DEFAULT_REFUSAL_NEXT_STEP = (
    "Call onboard(force_new=true) to mint a fresh process identity, or pass "
    "parent_agent_id only for a real handoff from an exited predecessor."
)
_DEFAULT_REFUSAL_SAFE_OPTIONS = (
    {
        "action": "start_fresh",
        "call": "onboard(force_new=true)",
        "when": "This is a new process-instance with no causal predecessor.",
    },
    {
        "action": "declare_lineage",
        "call": "onboard(force_new=true, parent_agent_id=<prior UUID>, spawn_reason='explicit')",
        "when": "A finished predecessor explicitly handed this work to you.",
    },
    {
        "action": "stay_read_only",
        "call": "get_governance_metrics() or list_tools()",
        "when": "You do not yet have caller-proven identity for a write.",
    },
)
_DEFAULT_REFUSAL_DO_NOT = (
    "Do not retry bare identity(agent_uuid=..., resume=true); UUID alone is not ownership proof.",
)


# ─── Recovery wording for a process that may already hold an identity ───
#
# One source for every surface that tells a caller how to get back to its own
# identity: the unbound metrics read (core._unbound_next_action), the strict
# write refusal for a server-inferred binding and the identity_assurance
# breadcrumb (updates/phases.py, mirrored word for word by
# services/identity_payloads._how_to_strengthen), and the strict refusal for a
# call that resolved no identity (session_miss_refusal_options below). When
# the caller sent no id of its own, each leads with the client_session_id its
# own start_session returned, and a mint is offered only to a process that
# never called start_session: a process that already holds an identity and
# mints again splits its work across two. When the caller sent an id that
# names nothing, repeating it cannot help; the rebind leads there, and the
# mint is for a process with nothing on this server to rebind to.

# How a caller turns a server-inferred binding into a caller-proven one. The
# rebind names the id identity() returns: a retry without it resolves by
# transport inference again and is refused again.
CALLER_PROOF_REMEDY = (
    "pass the client_session_id returned by start_session explicitly on "
    "the next call; adapters may inject it automatically. If this transport "
    "cannot retain that binding, use identity(agent_uuid=..., "
    "continuity_token=..., resume=true) as an explicit same-live-process "
    "rebind and pass the client_session_id it returns, instead of attaching "
    "continuity_token to ordinary tool calls"
)

# A caller-sent id that resolves to nothing: repeating it cannot help.
SESSION_ID_NAMES_NO_IDENTITY = (
    "The client_session_id on this call names no identity on this server "
    "(never minted here, or its binding expired), so repeating it cannot help."
)

# The mint, with lineage only for a real handoff.
FRESH_MINT_STEP = (
    "start_session(force_new=true); add parent_agent_id=<prior_uuid>, "
    "spawn_reason='explicit' only to continue a finished predecessor's work."
)

# How a caller sets its own cosmetic display name. identity() resolves the
# caller from what the call carries; a call carrying only name= falls back to
# the transport's signals, and on a shared route (an IP:UA fingerprint, an
# onboard pin) those can resolve a co-located agent, which then gets the name
# (the identity tool's description says so). Every hint that shows how to set
# a name uses this form, the one the knowledge write's auto-name warning uses.
SET_DISPLAY_NAME_CALL = "identity(client_session_id='...', name='YourName')"
SET_DISPLAY_NAME_SESSION_NOTE = (
    "pass the client_session_id start_session returned to this process"
)


def caller_sent_usable_session_id(arguments) -> bool:
    """Whether the caller itself sent a usable client_session_id on this call.

    One rule for every surface that branches on it (the REST prebind and
    strict gate, the /mcp/ session-miss refusal, both unbound metrics reads):
    an id the transport put there (fingerprint injection, or a REST session
    header copied into the arguments) is not the caller's, and one that
    normalizes to nothing (blank, whitespace, symbols only) was never looked
    up, so neither is "an id that names no identity".
    """
    if not isinstance(arguments, dict):
        return False
    from src.mcp_handlers.context import (
        get_csid_injected_source,
        get_csid_transport_injected,
    )
    from src.mcp_handlers.identity.session import normalize_client_session_id

    return bool(
        normalize_client_session_id(arguments.get("client_session_id"))
        and not get_csid_transport_injected()
        and get_csid_injected_source() is None
    )


REBIND_RETURNS_SESSION_ID = (
    "identity(agent_uuid=..., continuity_token=..., resume=true) returns it"
)

# A presented continuity_token that failed its signature check. Said on
# every refusal that has the fact, so a caller is not sent to rebind with it.
TOKEN_FAILED_VERIFICATION = (
    "The continuity_token you presented failed verification (malformed, "
    "truncated, or expired secret) and could not prove ownership."
)

DO_NOT_MINT_A_SECOND_IDENTITY = (
    "If this process already called start_session, do not call "
    "start_session(force_new=true) to clear this refusal: a second identity "
    "splits this process's work from the first."
)


def session_miss_refusal_options(
    tool_name: str,
    *,
    caller_sent_session_id: bool,
) -> dict:
    """hint / next_step / safe_options / do_not for a call that resolved no
    identity under STRICT_IDENTITY_REQUIRED (``session_resolve_miss`` on
    /mcp/, an unbound required call on REST).

    The defaults above lead with ``onboard(force_new=true)``, which is right
    for the bare-onboard lineage refusal and wrong here: the most common
    caller of a required tool that resolves nothing is a process that called
    start_session and did not send its id on this call. Telling it to mint
    splits its work across two identities.

    Branches only on what the caller itself sent, as the unbound read does.
    With no client_session_id of its own on the call, the retry with that id
    leads and the mint is the branch for a process that never called
    start_session. With a caller-sent id that names nothing, repeating it
    cannot help, so the rebind leads, and the mint is for a process that
    cannot rebind (it never onboarded here, or lost its uuid and token).
    ``caller_sent_session_id`` must exclude an id the transport put on the
    call: that id is the server's inference, not the caller's.
    """
    retry_call = f"{tool_name}(..., client_session_id=<from start_session>)"
    retry_option = {
        "action": "retry_with_client_session_id",
        "call": retry_call,
        "when": (
            "This process called start_session and still has the "
            "client_session_id it returned."
        ),
    }
    rebind_option = {
        "action": "rebind_then_retry",
        "call": (
            "identity(agent_uuid=<uuid>, continuity_token=<token>, "
            f"resume=true), then {tool_name}(..., "
            "client_session_id=<from identity>)"
        ),
        "when": (
            "You lost the client_session_id but still hold this live "
            "process's uuid and continuity_token."
        ),
    }
    read_only_option = {
        "action": "stay_read_only",
        "call": "check_working_state(client_session_id=<from start_session>)",
        "when": (
            "You want to read state without writing. Without the "
            "client_session_id the read returns unbound."
        ),
    }
    mint_option = {
        "action": "start_session_first",
        "call": (
            f"start_session(force_new=true), then {tool_name}(..., "
            "client_session_id=<from start_session>)"
        ),
        "when": "This process never called start_session on this server.",
    }
    lineage_option = {
        "action": "declare_lineage",
        "call": (
            "start_session(force_new=true, parent_agent_id=<prior UUID>, "
            "spawn_reason='explicit')"
        ),
        "when": (
            "This process never called start_session, and a finished "
            "predecessor explicitly handed its work to you."
        ),
    }
    if caller_sent_session_id:
        # The id this process sent is gone (or was never minted here), so no
        # retry with it can succeed. A process that still holds its uuid and
        # continuity_token rebinds; one that cannot (never onboarded here, or
        # lost both) has no identity on this server to split, and mints.
        return {
            "hint": (
                SESSION_ID_NAMES_NO_IDENTITY
                + " Under strict identity nothing is minted for this call. "
                "If this process still holds its uuid and continuity_token, "
                "use identity(agent_uuid=..., continuity_token=..., "
                "resume=true) as an explicit same-live-process rebind and "
                "pass the client_session_id it returns. Otherwise mint one: "
                + FRESH_MINT_STEP
            ),
            "next_step": (
                "If this process still holds its uuid and continuity_token, "
                "rebind with identity(agent_uuid=..., continuity_token=..., "
                f"resume=true) and retry {tool_name} with the "
                "client_session_id it returns. Otherwise call "
                "start_session(force_new=true) first."
            ),
            "safe_options": (
                rebind_option,
                {
                    **mint_option,
                    "when": (
                        "This process cannot rebind: it never called "
                        "start_session on this server, or it no longer holds "
                        "its uuid and continuity_token."
                    ),
                },
                {
                    **lineage_option,
                    "when": (
                        "As start_session_first, and a finished predecessor "
                        "explicitly handed its work to you."
                    ),
                },
            ),
            "do_not": _DEFAULT_REFUSAL_DO_NOT,
        }
    return {
        "hint": (
            "No identity resolved for this call, and under strict identity "
            "nothing is minted for it: you sent no client_session_id, and "
            "nothing else on the call names a session this server knows. To "
            "retry, " + CALLER_PROOF_REMEDY + "."
        ),
        "next_step": (
            "If this process already called start_session, retry "
            f"{tool_name} with the client_session_id it returned. If you no "
            "longer have it, " + REBIND_RETURNS_SESSION_ID + ". If this "
            "process never called start_session, call "
            "start_session(force_new=true) first."
        ),
        "safe_options": (
            retry_option,
            rebind_option,
            read_only_option,
            mint_option,
            lineage_option,
        ),
        "do_not": (*_DEFAULT_REFUSAL_DO_NOT, DO_NOT_MINT_A_SECOND_IDENTITY),
    }


# ─── Recovery keyed on why a required call resolved no identity ───
#
# A session miss is one cause among several. The resolver can also refuse a
# session that does name an identity (a hijack guard, a substrate resident
# over HTTP, a continuity_token naming an inactive agent) or fail on the
# server. Each cause needs its own recovery, and telling a refused or
# server-failed caller that its id "names no identity" is false. Both
# transports pick the recovery here from the resolver's own result, so they
# cannot drift on which cause gets which text.


def unbound_resolution_record(
    resolved,
    *,
    token_failed_verification: bool,
    caller_sent_session_id: bool,
    resolution_raised: bool = False,
) -> dict:
    """What a call's identity resolution returned when it bound nothing, in
    the one shape both transports record (context.set_unbound_resolution).

    ``resolved`` is the resolver's result (None when it raised, with
    ``resolution_raised``). Only the keys that say why are kept; a record
    with no ``error`` key is a resolution that ran and produced nothing
    usable. ``caller_sent_session_id`` must come from
    ``caller_sent_usable_session_id``.
    """
    record = {
        key: resolved[key]
        for key in ("error", "reason", "message", "resume_failed", "created")
        if isinstance(resolved, dict) and key in resolved
    }
    if resolution_raised:
        record["resolution_raised"] = True
    if token_failed_verification:
        record["token_failed_verification"] = True
    record["caller_sent_session_id"] = caller_sent_session_id
    return record


def unbound_cause(resolve_result: dict | None) -> str:
    """Why a call resolved no identity, from the resolver's own result.

    One classification for the strict refusal (``unbound_call_refusal``) and
    the unbound metrics read (``core.unbound_metrics_payload``), so the two
    cannot disagree about the same resolver result:

    - ``no_resolution``: no resolution ran (None).
    - ``session_miss``: nothing is bound to the session the call named.
    - ``resolution_failed``: the session lookup raised
      (``session_resolve_miss`` with reason ``pg_lookup_exception``), or the
      result carries no error and no binding. A server failure, not a miss.
    - ``hijack_guard``: the session names an identity and a hijack guard
      refused the resume (#1319).
    - ``resume_refused``: any other resolver refusal (a substrate resident
      over HTTP, a continuity_token naming an inactive agent).
    """
    if resolve_result is None:
        return "no_resolution"
    error = resolve_result.get("error")
    if error == "session_resolve_miss":
        if resolve_result.get("reason") == "pg_lookup_exception":
            return "resolution_failed"
        return "session_miss"
    if error == "resume_rejected_hijack_guard":
        return "hijack_guard"
    if error or resolve_result.get("resume_failed"):
        return "resume_refused"
    return "resolution_failed"


# What to do when identity resolution failed on the server. Shared by the
# strict refusal (resolution_failed_refusal_options) and the unbound read.
# Worded without "onboard" as a verb: check_working_state's envelope renames
# canonical tool names in its hints (onboard becomes start_session), which
# turned "a missing onboard" into "a missing start_session".
RESOLUTION_FAILED_NEXT_STEP = (
    "Retry the call. If it keeps failing, report it to the "
    "operator: this is a server-side failure, not a missing "
    "identity."
)
RESOLUTION_FAILED_DO_NOT = (
    "Do not mint a fresh identity only to get past this: the "
    "failure is on the server, and if you already have an "
    "identity a new one would split your work from it."
)


def resolution_failed_refusal_options() -> dict:
    """hint / next_step / safe_options / do_not when identity resolution
    failed on the server: the resolver raised, returned nothing usable, or
    could not read the session table (``session_resolve_miss`` with reason
    ``pg_lookup_exception``). The id on the call may be fine, so the retry
    leads and onboarding is not offered.
    """
    return {
        "hint": (
            "The server could not resolve an identity for this call "
            "because identity resolution failed internally, and "
            "strict identity mode refuses rather than running the "
            "tool unattributed. The tool handler did not run."
        ),
        "next_step": RESOLUTION_FAILED_NEXT_STEP,
        # The defaults steer a caller toward onboarding, which is the right
        # advice for a missing identity and the wrong one here.
        "safe_options": (
            {
                "action": "retry",
                "call": "the same call, unchanged",
                "when": "Identity resolution failed on the server and may recover.",
            },
            {
                "action": "stay_read_only",
                "call": "get_governance_metrics() or list_tools()",
                "when": "Calls that need no identity keep working while resolution fails.",
            },
        ),
        "do_not": (RESOLUTION_FAILED_DO_NOT,),
    }


def hijack_guard_refusal_hint(
    resolve_result: dict,
    *,
    token_failed_verification: bool,
) -> str:
    """The hint for a resume the identity hijack guard rejected (#1319):
    which guard, and whether the presented continuity_token failed
    verification. The whole point of failing closed is that the old silent
    phantom mint told the caller nothing.
    """
    return (
        "Your session resume was rejected by the identity "
        "hijack guard "
        f"({resolve_result.get('reason', 'unknown')})."
        + (
            " " + TOKEN_FAILED_VERIFICATION
            if token_failed_verification
            else ""
        )
        + " Nothing was written. Mint a new identity with "
        "start_session(force_new=true, parent_agent_id="
        "<your prior uuid, which must have exited>, "
        "spawn_reason=\"explicit\"), or, if this is the same live process, "
        "rebind with identity(agent_uuid=<uuid>, continuity_token=<token>, "
        "resume=true)."
    )


def hard_resume_refusal_options(resolve_result: dict) -> dict:
    """hint (and, for a substrate resident, next_step / safe_options /
    do_not) for a terminal resolver refusal other than a session miss or a
    hijack-guard rejection: the resolver's own message, which names the cause.
    """
    resolve_error = resolve_result.get("error") or "resume_failed"
    if resolve_result.get("reason") == "pg_lookup_exception":
        return resolution_failed_refusal_options()
    options: dict = {
        "hint": resolve_result.get("message") or (
            f"Identity resume was refused ({resolve_error}). Nothing was written."
        ),
    }
    if resolve_error == "substrate_anchored_uuid_requires_uds":
        options.update({
            "next_step": (
                "Retry this substrate-enrolled resident through "
                "UNITARES_UDS_SOCKET so governance can verify kernel peer "
                "credentials."
            ),
            "safe_options": (
                {
                    "action": "use_attested_uds",
                    "call": "Retry the same request through UNITARES_UDS_SOCKET.",
                    "when": (
                        "The resident is launchd-managed and its substrate "
                        "claim matches the running executable."
                    ),
                },
                {
                    "action": "inspect_enrollment",
                    "call": "Verify the registered launchd label and executable path.",
                    "when": "The attested UDS request is still refused.",
                },
            ),
            "do_not": (
                "Do not retry a substrate-anchored session over HTTP; bearer "
                "or session material is not process attestation.",
            ),
        })
    return options


# Where a rebind gets its token when the one on the call failed verification.
USE_THIS_PROCESS_LATEST_TOKEN = (
    "The token on this call failed verification, so use the one "
    "from this process's latest start_session or identity response."
)


def _with_failed_token(options: dict) -> dict:
    """Session-miss recovery for a call whose continuity_token failed: the
    failure leads the hint and next step, and the rebind option asks for a
    current token instead of the one that just failed."""
    out = dict(options)
    out["hint"] = TOKEN_FAILED_VERIFICATION + " " + options["hint"]
    out["next_step"] = TOKEN_FAILED_VERIFICATION + " " + options["next_step"]
    out["safe_options"] = tuple(
        {
            **option,
            "when": option["when"] + " " + USE_THIS_PROCESS_LATEST_TOKEN,
        }
        if option.get("action") == "rebind_then_retry"
        else option
        for option in options["safe_options"]
    )
    return out


def unbound_call_refusal(
    tool_name: str,
    resolve_result: dict | None,
    *,
    caller_sent_session_id: bool,
    token_failed_verification: bool = False,
) -> tuple[dict, dict]:
    """Recovery for a required call that resolved no identity under
    STRICT_IDENTITY_REQUIRED, keyed on why it resolved none.

    Returns ``(options, surface_context)``: keyword overrides for
    ``strict_identity_refusal_payload``, and the keys the emission point adds
    to its own ``surface_context``. ``resolve_result`` is the resolver's
    result for this call, or None when no resolution ran for it.

    - ``session_resolve_miss``: no session binding for what the call named.
      ``session_miss_refusal_options``, the caller's own id first. The
      ``pg_lookup_exception`` form is not a miss: the session lookup raised,
      so the id may be fine and a retry may succeed.
    - ``resume_rejected_hijack_guard``: the session names an identity and a
      hijack guard refused the resume; the hint names the guard.
    - Any other error (a substrate resident over HTTP, a continuity_token
      naming an inactive agent): the resolver's own message.
    - No error and no binding: resolution failed on the server.
    - No resolution ran: the session-miss recovery, since nothing resolved.
    """
    if resolve_result is None:
        return (
            session_miss_refusal_options(
                tool_name, caller_sent_session_id=caller_sent_session_id
            ),
            {},
        )
    cause = unbound_cause(resolve_result)
    if cause == "session_miss":
        options = session_miss_refusal_options(
            tool_name, caller_sent_session_id=caller_sent_session_id
        )
        if token_failed_verification:
            # A malformed or expired token also lands here (no uuid in it to
            # resume). Say so, and do not offer that token for the rebind.
            return _with_failed_token(options), {"continuity_token_invalid": True}
        return options, {}
    if cause == "hijack_guard":
        surface = {"resume_rejected_reason": resolve_result.get("reason")}
        if token_failed_verification:
            surface["continuity_token_invalid"] = True
        return (
            {
                "hint": hijack_guard_refusal_hint(
                    resolve_result,
                    token_failed_verification=token_failed_verification,
                ),
            },
            surface,
        )
    if cause == "resume_refused":
        return hard_resume_refusal_options(resolve_result), {
            "resume_rejected_reason": resolve_result.get("error") or "resume_failed",
        }
    return resolution_failed_refusal_options(), resolution_failed_surface(
        resolve_result
    )


def resolution_failed_surface(resolve_result: dict) -> dict:
    """The surface keys for a server-side resolution failure, naming its kind
    as the /mcp/ strict gate names it (``exception``, ``unusable_result``),
    or ``pg_lookup_exception`` for a session lookup that raised."""
    if resolve_result.get("reason") == "pg_lookup_exception":
        kind = "pg_lookup_exception"
    elif resolve_result.get("resolution_raised"):
        kind = "exception"
    else:
        kind = "unusable_result"
    return {
        "identity_resolution": "failed",
        "identity_resolution_failure": kind,
    }


# The #425 typed refusal is the one success-SHAPED payload that is not a
# success: `strict_identity_refusal_payload` is deliberately "a structured
# success-shape, not an error" (see below), so it carries `success: true` with
# no `error` key. Every consumer that branches on success/error therefore
# misses it unless it checks this marker. `rollout_flag` is written by
# `strict_identity_refusal_payload` and by nothing else in the codebase, so it
# is a precise marker: no other success payload can false-positive on it.
#
# `rollout_flag`'s own name gives a caller no reason to suspect it means
# "this was refused" -- it reads like a feature-flag echo, not an error
# indicator, so a generic caller with no knowledge of #425 has nothing to
# key on (2026-09-27 review finding: "an error path that reports success").
# `refused` (below, in `strict_identity_refusal_payload`) is the
# self-describing sibling for exactly that caller: a plain boolean, present
# only on this payload, that says what it means without decoding a magic
# string. It is deliberately NOT `success: false` or an `error` key -- see
# that function's docstring for why a real error shape here reintroduces the
# #425 ghost-leak (retry-with-mint catches a generic tool failure and mints a
# fresh identity on every refused call). `identity_refusal_status` below
# still keys on `rollout_flag` alone (its one-writer invariant is pinned by
# TestPredicate.test_the_marker_has_exactly_one_writer in
# tests/test_identity_refusal_predicate_2134.py); `refused` is additive, not
# a second source of truth.
IDENTITY_REFUSAL_MARKER = "STRICT_IDENTITY_REQUIRED"


def identity_refusal_status(payload: object) -> str | None:
    """Return the refusal ``status`` if ``payload`` is a #425 typed refusal.

    ``status`` varies by emission point (``identity_required``,
    ``lineage_declaration_required``, ...) and is a bounded server-authored
    literal. Returns None for anything else.

    Lives here, beside the builder, for the reason the builder itself is
    single-sourced: the shape and the test for the shape must not drift apart.
    Consumers: ``services/tool_usage_recorder.py`` (so a refusal is not counted
    as a successful call) and ``middleware/envelope_step.py`` (so a refusal is
    not rebuilt into an ordinary check-in).
    """
    if not isinstance(payload, dict):
        return None
    if payload.get("rollout_flag") != IDENTITY_REFUSAL_MARKER:
        return None
    status = payload.get("status")
    return str(status) if status else "identity_required"


def strict_identity_refusal_payload(
    tool_name: str,
    *,
    status: str = "identity_required",
    hint: str | None = None,
    next_step: str | None = None,
    safe_options: list[dict] | tuple[dict, ...] | None = None,
    do_not: list[str] | tuple[str, ...] | None = None,
    identity_assurance: dict | None = None,
    surface_context: dict | None = None,
) -> dict:
    """The #425 typed-refusal shape, single-sourced.

    Consumed by EVERY refusal emission point: the MCP dispatch middleware
    (identity_step.py, wrapped in success_response), the REST gate
    (http_tool_service.execute_http_tool, returned raw), the
    process_agent_update Path-C refusal (updates/phases.py, hint
    override), and the bare-onboard Path-B refusal (identity/handlers.py,
    status+hint overrides — its status is deliberately
    ``lineage_declaration_required``). Stage-1 burn-in (2026-06-11; the
    burn-in note is not kept in the public tree) found the
    surfaces drifting — empty ontology_ref on two of them, divergent
    fields — so the shape lives here and the emission points cannot
    drift (same single-source discipline as core.unbound_metrics_payload).

    A structured success-shape, not an error: error responses invite
    retry-with-mint catch paths and would reintroduce the ghost leak.

    ``refused: true`` is the self-describing marker for a caller who does
    not know the #425 contract (2026-09-27 review finding: the payload
    otherwise gives a naive caller nothing to distinguish it from a real
    success — ``rollout_flag`` carries the same information but its name
    reads as a feature-flag echo, not an error indicator). It is additive:
    ``identity_refusal_status`` still keys on ``rollout_flag`` alone, and
    this does not touch ``success`` or add an ``error`` key, so it cannot
    trip generic success/error branching (that branching is exactly what
    caused the ghost leak the paragraph above describes -- see
    ``_raise_for_tool_failure`` in ``agents/sdk/src/unitares_sdk/client.py``,
    which raises on ``success is False`` alone, before the SDK's own
    #425-aware detection ever runs).
    """
    payload = {
        "status": status,
        "tool": tool_name,
        "tool_class": "required",
        "refused": True,
        "hint": hint if hint is not None else _DEFAULT_REFUSAL_HINT,
        "next_step": next_step if next_step is not None else _DEFAULT_REFUSAL_NEXT_STEP,
        "safe_options": [
            dict(option) for option in (
                safe_options if safe_options is not None else _DEFAULT_REFUSAL_SAFE_OPTIONS
            )
        ],
        "do_not": list(do_not if do_not is not None else _DEFAULT_REFUSAL_DO_NOT),
        "ontology_ref": "docs/ontology/identity.md#operational-contract",
        "rollout_flag": "STRICT_IDENTITY_REQUIRED",
    }
    if identity_assurance is not None:
        payload["identity_assurance"] = dict(identity_assurance)
    if surface_context is not None:
        payload["surface_context"] = dict(surface_context)
    return payload


# ─── #425 server-inferred binding: one exemption, one refusal ───
#
# The strict check-in gate (updates/phases.py) and the knowledge write path
# (knowledge/handlers.py) both decide what to do with a write whose identity
# was server-inferred: a fingerprint pin, a transport-injected
# client_session_id or a context fallback, not a proof the caller supplied.
# Both ask the same question of the RESOLVED agent and both refuse the same
# way, so the rule lives here once.


_EXEMPTION_LOOKUP_TIMEOUT_SECONDS = 0.5


async def _check_exempt_from_caller_proof(agent_uuid: str) -> bool:
    """Unwrapped substrate-exemption lookup shared by handler-owned and
    centralized-gate entry points. Raises on DB/predicate errors so
    ``resolve_caller_proof_exemption`` can log them before failing closed."""
    from src.db import get_db

    if await get_db().is_substrate_earned(agent_uuid):
        return True
    from src.identity.substrate import verify_substrate_earned

    result = await verify_substrate_earned(agent_uuid)
    return bool((result.get("conditions") or {}).get("dedicated_substrate"))


async def is_exempt_from_caller_proof(agent_uuid: str | None) -> bool:
    """True when the resolved agent is a substrate-earned resident eligible for
    inferred-binding exemption.

    Substrate-earned residents legitimately re-resolve a stable identity
    across restarts by fingerprint or sticky binding, so their binding can be
    server-inferred by design. On the centralized strict gate, this exemption is
    restricted strictly to the narrow ``_INFERRED_BINDING_RESIDENT_EXEMPT_TOOLS``
    allowlist — never to operator, admin, config, calibration, lifecycle,
    dialectic, export, or external-egress tools — while ``core.substrate_claims``
    residents are additionally rejected over HTTP by ``substrate_http_reject``.

    Exempt when ``is_substrate_earned`` holds (core.substrate_claims and the
    Pi allowlist), or when ``verify_substrate_earned`` reports
    ``dedicated_substrate`` (embodied, or persistent plus an anchor). The
    second covers embodied or anchored residents that are not in
    substrate_claims, and keys on ``dedicated_substrate`` rather than full
    R4 ``earned`` so a freshly restarted resident that has not yet met the
    tenure bar is still exempt.

    Fails closed: no agent or any error from either predicate is not exempt.
    The centralized gate applies its bounded lookup timeout and failure logging
    inside ``resolve_caller_proof_exemption`` so handler-owned check-ins and
    knowledge writes keep their existing contract unchanged.
    """
    if not agent_uuid:
        return False
    try:
        return await _check_exempt_from_caller_proof(agent_uuid)
    except Exception:
        return False


async def resolve_caller_proof_exemption(agent_uuid: str | None) -> bool:
    """Evaluate caller-proof exemption at most once per request for a given
    ``agent_uuid`` on the centralized strict gate, bounded by
    ``_EXEMPTION_LOOKUP_TIMEOUT_SECONDS``.

    Both the admission-gated renewal branch (``identity_step.py`` /
    ``http_routes/access.py``) and the final centralized gate
    (``inferred_binding_gate_refusal``) read this helper so renewal and
    enforcement can never diverge if a second lookup times out or errors.
    Timeouts and lookup errors are logged before failing closed so operators
    can distinguish slow or failing DB lookups from non-exempt callers.
    """
    if not agent_uuid:
        return False
    from src.mcp_handlers.context import (
        get_caller_proof_exemption,
        set_caller_proof_exemption,
    )

    cached = get_caller_proof_exemption()
    if cached is not None and cached[0] == agent_uuid:
        return cached[1]
    try:
        # Delegate to is_exempt_from_caller_proof when patched in tests, else
        # invoke the unwrapped helper so DB errors reach our warning log.
        if is_exempt_from_caller_proof is _DEFAULT_IS_EXEMPT_FN:
            coro = _check_exempt_from_caller_proof(agent_uuid)
        else:
            coro = is_exempt_from_caller_proof(agent_uuid)
        exempt = await asyncio.wait_for(
            coro,
            timeout=_EXEMPTION_LOOKUP_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        logger.warning(
            "[IDENTITY_GATE] caller-proof exemption lookup timed out after %.2fs "
            "for agent %s...; failing closed (not exempt)",
            _EXEMPTION_LOOKUP_TIMEOUT_SECONDS,
            agent_uuid[:12],
        )
        exempt = False
    except Exception as exc:
        logger.warning(
            "[IDENTITY_GATE] caller-proof exemption lookup failed for agent %s...: "
            "%s; failing closed (not exempt)",
            agent_uuid[:12],
            exc,
        )
        exempt = False
    set_caller_proof_exemption((agent_uuid, exempt))
    return exempt


_DEFAULT_IS_EXEMPT_FN = is_exempt_from_caller_proof


def _format_retry_call(
    retry_call: str,
    *,
    action: str | None = None,
    session_placeholder: str = "<from start_session>",
) -> str:
    if action:
        return (
            f"{retry_call}(action='{action}', ..., "
            f"client_session_id={session_placeholder})"
        )
    return f"{retry_call}(..., client_session_id={session_placeholder})"


def inferred_binding_refusal_payload(
    tool_name: str,
    *,
    retry_call: str,
    retry_label: str,
    identity_assurance: dict | None,
    surface_context: dict | None,
    read_only_option: dict | None = None,
    operation_noun: str = "write",
    action: str | None = None,
) -> dict:
    """The strict refusal for a required call that resolved by transport inference.

    ``retry_call`` is the tool the caller retries with its client_session_id
    (``sync_state`` for a check-in) and ``retry_label`` how the next step
    names the operation. ``action`` inserts ``action='<action>'`` into router
    retry examples. ``operation_noun`` defaults to ``"write"`` for backward
    compatibility with existing callers and can be ``"call"`` for non-write
    required tools. ``read_only_option`` replaces the default read-only route
    (a state read, which suits a check-in) with the read that suits the
    refused tool. Every route leads back to this process's own
    client_session_id. continuity_token appears only inside identity(), and a
    mint is offered last and only to a process that never called
    start_session (the pin can resolve a never-onboarded process to a
    co-located sibling); nothing here tells a process that already holds an
    identity to mint a second one.
    """
    retry_with_csid = _format_retry_call(
        retry_call, action=action, session_placeholder="<from start_session>"
    )
    retry_after_rebind = _format_retry_call(
        retry_call, action=action, session_placeholder="<from identity>"
    )
    default_read_only_when = (
        "You want to read state without writing. Without the "
        "client_session_id the read returns unbound."
        if operation_noun == "write"
        else "You want a read-only working-state check instead. Without the "
        "client_session_id the read returns unbound."
    )
    return strict_identity_refusal_payload(
        tool_name,
        hint=(
            f"This {operation_noun} resolved an identity by transport inference "
            "(fingerprint, pin or injected session id), not by a proof "
            f"you supplied, and under strict identity a {operation_noun} needs a "
            "caller-proven binding. To retry, "
            + CALLER_PROOF_REMEDY
            + "."
        ),
        next_step=(
            f"Retry this {operation_noun} ({retry_label}) "
            "with the client_session_id your start_session() "
            "returned. If you no longer have it, "
            + REBIND_RETURNS_SESSION_ID
            + "; a retry without it is refused "
            "again. If this process never called start_session, "
            "call start_session(force_new=true) first."
        ),
        safe_options=[
            {
                "action": "retry_with_client_session_id",
                "call": retry_with_csid,
                "when": (
                    "This process called start_session and still has "
                    "the client_session_id it returned."
                ),
            },
            {
                "action": "rebind_then_retry",
                "call": (
                    "identity(agent_uuid=<uuid>, continuity_token=<token>, "
                    f"resume=true), then {retry_after_rebind}"
                ),
                "when": (
                    "You lost the client_session_id but still hold this "
                    "live process's uuid and continuity_token."
                ),
            },
            dict(read_only_option) if read_only_option is not None else {
                "action": "stay_read_only",
                "call": "check_working_state(client_session_id=<from start_session>)",
                "when": default_read_only_when,
            },
            {
                "action": "start_session_first",
                "call": (
                    f"start_session(force_new=true), then {retry_with_csid}"
                ),
                "when": (
                    "This process never called start_session; the "
                    f"identity this {operation_noun} resolved to is not its own."
                ),
            },
        ],
        do_not=[
            *_DEFAULT_REFUSAL_DO_NOT,
            DO_NOT_MINT_A_SECOND_IDENTITY,
        ],
        identity_assurance=identity_assurance,
        surface_context=surface_context,
    )


# ─── Centralized strict server-inferred binding gate (#425 parity) ───
#
# Every ``requires_identity="required"`` call whose identity was
# ``proof_origin == "server_inferred"`` passes through one shared async policy
# on both /mcp/ (``enforce_caller_proven_identity`` in PRE_DISPATCH_STEPS) and
# REST (``_inferred_binding_refusal_or_none`` in ``execute_http_tool``):
#
#   - ``handler_owned``: handlers that implement bespoke server-inferred
#     semantics (process_agent_update bespoke identity_assurance refusal, and
#     knowledge/leave_note severity-tiered anonymous downgrade + per-action
#     writer guards). ``knowledge(action="notices")`` is deliberately excluded
#     so it receives a typed #425 refusal instead of a generic error.
#   - ``reject`` (narrow explicit allowlist): non-privileged resident-routine
#     tools where substrate-earned residents may continue on a server-inferred
#     binding (``await is_exempt_from_caller_proof(bound_agent_id)``).
#   - ``reject_no_exempt`` (fail-closed default for EVERY other required tool
#     and any future required tool): refuses server-inferred bindings
#     unconditionally with NO substrate-resident exemption — covering operator,
#     admin, observe, calibration, config, lifecycle, dialectic, export,
#     external-egress/delegation, dashboard, and process-binding surfaces.
_INFERRED_BINDING_HANDLER_OWNED_CALLS = call_set(
    "identity_bootstrap.inferred_binding_handler_owned",
    tools=("process_agent_update", "leave_note"),
    actions=(
        ("knowledge", "store"),
        ("knowledge", "update"),
        ("knowledge", "note"),
        ("knowledge", "cleanup"),
        ("knowledge", "synthesize"),
        ("knowledge", "supersede"),
        ("knowledge", "promote"),
        ("knowledge", "audit"),
    ),
)

_INFERRED_BINDING_RESIDENT_EXEMPT_CALLS = call_set(
    "identity_bootstrap.inferred_binding_resident_exempt",
    tools=(
        "outcome_event",
        "record_progress_pulse",
        "mark_response_complete",
        "get_trajectory_status",
        "verify_trajectory_identity",
        "outcome_correlation",
        "simulate_update",
    ),
)
_INFERRED_BINDING_RESIDENT_EXEMPT_TOOLS = _INFERRED_BINDING_RESIDENT_EXEMPT_CALLS.tools

_POLICY_SEVERITY = {
    "handler_owned": 0,
    "reject": 1,
    "reject_no_exempt": 2,
}


def inferred_binding_policy_class(
    canonical_name: str, action: str | None
) -> str:
    """Classify how the centralized strict gate handles a server-inferred call.

    Fails closed to ``"reject_no_exempt"`` so operator, privileged, cross-agent,
    external-egress, and future required tools never inherit substrate-resident
    exemption by default.
    """
    if canonical_name in _INFERRED_BINDING_HANDLER_OWNED_CALLS.tools:
        return "handler_owned"
    if (
        isinstance(action, str)
        and (canonical_name, action) in _INFERRED_BINDING_HANDLER_OWNED_CALLS.actions
    ):
        return "handler_owned"
    if canonical_name in _INFERRED_BINDING_RESIDENT_EXEMPT_CALLS.tools:
        return "reject"
    return "reject_no_exempt"


def _resolve_effective_inferred_call(
    tool_name: str,
    arguments: dict | None,
) -> tuple[object, str, str | None, str | None, str] | None:
    """Resolve the strictest non-``pre_onboard`` view and policy class across
    every unwrapped ``kwargs`` depth.

    Returns ``(effective_view, canonical_name, action, action_source,
    policy_class)`` or ``None`` if every relevant view is ``pre_onboard``.
    Single-sourced so both ``inferred_binding_gate_refusal`` and the
    pre-refusal persistence suppression guard judge the exact same call.
    """
    from src.mcp_handlers.decorators import (
        get_call_identity_requirement,
        resolve_canonical_action_and_source,
    )

    views = [arguments]
    if isinstance(arguments, dict):
        from src.mcp_handlers.middleware.params_step import unwrapped_views

        views = unwrapped_views(arguments)

    def _is_pre_onboard(view) -> bool:
        return get_call_identity_requirement(tool_name, view) == "pre_onboard"

    explicit_views = [
        view
        for view in views
        if resolve_canonical_action_and_source(tool_name, view)[2]
        in ("explicit", "alias_injected")
    ]
    if _is_pre_onboard(views[-1]) and all(_is_pre_onboard(v) for v in explicit_views):
        return None

    candidate_views = [
        view for view in (views[-1], *explicit_views) if not _is_pre_onboard(view)
    ]
    if not candidate_views:
        return None

    effective_view = candidate_views[0]
    effective_canonical, effective_action, effective_source = (
        resolve_canonical_action_and_source(tool_name, effective_view)
    )
    policy_class = inferred_binding_policy_class(
        effective_canonical, effective_action
    )
    for view in candidate_views[1:]:
        cand_canonical, cand_action, cand_source = resolve_canonical_action_and_source(
            tool_name, view
        )
        cand_policy = inferred_binding_policy_class(cand_canonical, cand_action)
        if _POLICY_SEVERITY[cand_policy] > _POLICY_SEVERITY[policy_class]:
            effective_view = view
            effective_canonical = cand_canonical
            effective_action = cand_action
            effective_source = cand_source
            policy_class = cand_policy

    return (
        effective_view,
        effective_canonical,
        effective_action,
        effective_source,
        policy_class,
    )


def is_unproven_for_centralized_gate(bound_agent_id: str | None = None) -> bool:
    """True when the current request lacks per-process caller proof for the
    centralized strict gate.

    Covers both ``proof_origin == "server_inferred"`` (fingerprint, pin,
    injected CSID, sticky cache, bare OAuth client) AND connection-scoped
    ``session_resolution_source == "mcp_session_id"`` (shared across subagents
    on one MCP connection) so centralized-gate admission is consistent across
    cold and warm sticky-cache states. A verified continuity token matching
    ``bound_agent_id`` (``verified_token_proof_uuid``) satisfies caller proof
    even when ``session_resolution_source`` stays ``"mcp_session_id"`` for
    #1351 invalid-token warning accuracy. ``handler_owned`` check-in/knowledge
    paths retain their existing ``proof_origin == "server_inferred"`` rules
    for stateful ``Mcp-Session-Id`` callers.
    """
    from src.mcp_handlers.context import (
        get_session_proof_origin,
        get_session_resolution_source,
        get_verified_token_proof_uuid,
    )

    proof_origin = get_session_proof_origin()
    if (
        bound_agent_id
        and proof_origin == "caller_asserted"
        and get_verified_token_proof_uuid() == bound_agent_id
    ):
        return False
    if proof_origin == "server_inferred":
        return True
    return get_session_resolution_source() == "mcp_session_id"


def centralized_inferred_gate_policy(
    tool_name: str,
    arguments: dict | None,
    *,
    _depth: int = 0,
) -> str | None:
    """Return the centralized gate policy class (``"reject_no_exempt"`` or
    ``"reject"``) for ``(tool_name, arguments)``, or ``None`` if the call is
    ``pre_onboard`` or ``handler_owned``.

    Unwraps ``use_tool(tool_name=..., arguments=...)`` across all ``kwargs``
    depths (matching REST pre-dispatch) so wrapped gateway calls targeting a
    centralized-gate tool suppress pin TTL refresh until admission succeeds.
    """
    if tool_name == "use_tool" and isinstance(arguments, dict) and _depth < 2:
        from src.mcp_handlers.middleware.params_step import unwrapped_views

        strictest: str | None = None
        for view in unwrapped_views(arguments):
            if not isinstance(view, dict):
                continue
            target_name = view.get("tool_name")
            target_args = view.get("arguments")
            if isinstance(target_name, str) and (
                target_args is None or isinstance(target_args, dict)
            ):
                cand = centralized_inferred_gate_policy(
                    target_name, target_args, _depth=_depth + 1
                )
                if cand is not None and (
                    strictest is None
                    or _POLICY_SEVERITY[cand] > _POLICY_SEVERITY[strictest]
                ):
                    strictest = cand
        return strictest

    resolved = _resolve_effective_inferred_call(tool_name, arguments)
    if resolved is None or resolved[4] == "handler_owned":
        return None
    return resolved[4]


async def inferred_binding_gate_refusal(
    tool_name: str,
    arguments: dict | None,
    *,
    bound_agent_id: str | None,
    transport_surface: str,
) -> dict | None:
    """Centralized strict-identity refusal for unproven bindings.

    Returns a single-sourced typed refusal payload when:
      1. ``STRICT_IDENTITY_REQUIRED`` is active,
      2. a binding exists (``bound_agent_id`` is truthy),
      3. ``is_unproven_for_centralized_gate()`` holds (``proof_origin ==
         "server_inferred"`` or connection-scoped ``session_resolution_source
         == "mcp_session_id"``; ``None``/unknown origins pass conservatively),
      4. the call is not ``pre_onboard`` at any unwrapped ``kwargs`` depth,
      5. the canonical call's policy class is ``reject_no_exempt``, or
         ``reject`` and ``await is_exempt_from_caller_proof(bound_agent_id)``
         is False.

    Returns ``None`` when the call may proceed (or is ``handler_owned``).
    """
    if not bound_agent_id or not is_strict_identity_required():
        return None

    from src.mcp_handlers.context import (
        get_csid_injected_source,
        get_session_proof_origin,
        get_session_resolution_source,
    )

    if not is_unproven_for_centralized_gate(bound_agent_id):
        return None

    proof_origin = get_session_proof_origin()
    resolved = _resolve_effective_inferred_call(tool_name, arguments)
    if resolved is None:
        return None
    (
        effective_view,
        effective_canonical,
        effective_action,
        effective_source,
        policy_class,
    ) = resolved

    if policy_class == "handler_owned":
        return None

    if policy_class == "reject" and await resolve_caller_proof_exemption(bound_agent_id):
        return None

    from src.mcp_handlers.decorators import resolve_call_operation

    session_source = get_session_resolution_source()
    injected_source = get_csid_injected_source()
    if injected_source and session_source in (
        None,
        "explicit_client_session_id",
        "explicit_client_session_id_scoped",
    ):
        session_source = injected_source

    effective_proof_origin = (
        proof_origin if proof_origin == "server_inferred" else "server_inferred"
    )
    from src.services.identity_payloads import identity_assurance_from_source

    identity_assurance = identity_assurance_from_source(
        session_source or "server_inferred",
        proof_origin=effective_proof_origin,
    )

    call_op = resolve_call_operation(tool_name, effective_view)
    operation_noun = "call" if call_op.operation == "read" else "write"

    is_alias = tool_name != effective_canonical
    if is_alias and effective_action and effective_source == "explicit":
        retry_call = effective_canonical
        retry_action = effective_action
        retry_label = f"{effective_canonical}(action='{effective_action}')"
    elif is_alias:
        retry_call = tool_name
        retry_action = None
        if effective_action and effective_source == "alias_injected":
            retry_label = (
                f"{tool_name} / {effective_canonical}(action='{effective_action}')"
            )
        else:
            retry_label = f"{tool_name} / {effective_canonical}"
    elif effective_action:
        retry_call = effective_canonical
        retry_action = effective_action
        retry_label = f"{effective_canonical}(action='{effective_action}')"
    else:
        retry_call = effective_canonical
        retry_action = None
        retry_label = effective_canonical

    surface_context = {
        "transport_surface": transport_surface,
        "session_resolution_source": session_source,
        "proof_origin": (
            "connection_scoped"
            if session_source == "mcp_session_id" and proof_origin != "server_inferred"
            else effective_proof_origin
        ),
        "policy_class": policy_class,
        "lifecycle_automation": "not_confirmed",
    }
    if effective_action is not None:
        surface_context["action"] = effective_action

    return inferred_binding_refusal_payload(
        tool_name,
        retry_call=retry_call,
        retry_label=retry_label,
        identity_assurance=identity_assurance,
        surface_context=surface_context,
        operation_noun=operation_noun,
        action=retry_action,
    )
