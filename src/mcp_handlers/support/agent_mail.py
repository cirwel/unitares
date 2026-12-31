"""agent_mail: read the agent mailbox from anywhere the governance server is reachable."""

from __future__ import annotations

from typing import Any, Dict, Sequence

from mcp.types import TextContent

from src import agent_mail as mail
from src.logging_utils import get_logger

from ..context import (
    get_context_agent_id,
    get_csid_injected_source,
    get_session_proof_origin,
    get_session_resolution_source,
    get_session_signals,
    is_local_stdio_call,
)
from ..decorators import action_router
from ..identity.operator import is_operator_caller
from ..identity.session import READ_PROOF_TRANSPORT_SOURCES
from ..utils import error_response, success_response
from .agent_auth import require_argument

logger = get_logger(__name__)

_NEEDS_PROOF = (
    "Reading mail needs an identity you prove on the call: pass the client_session_id "
    "that start_session returned. Nothing was read."
)
_NOT_CONFIGURED = (
    "This server has no agent mailbox configured. The operator sets UNITARES_AGENT_MAIL_URL "
    "and UNITARES_AGENT_MAIL_TOKEN, or UNITARES_AGENT_MAIL_CONFIG, on the governance server. "
    "On the mailbox's host, unitares-mail reads it directly. Nothing was read."
)
_NOT_PERMITTED = (
    "Reading mail needs a request this server admitted on a credential, not on its network "
    "address alone: connect through an OAuth connector, an MCP bearer token, or the operator "
    "token, or call from the server's own machine. Nothing was read."
)
_ATTACHMENTS = "Attachments are listed, not served. On the mailbox's host, unitares-mail download fetches one."

# The same rule as file_claim's _caller: only a binding the caller proved on
# this call, from a source that names one agent, may read mail. An inferred
# binding (a shared Mcp-Session-Id, an X-Client-Id or OAuth client, an
# address) may be a neighbour's, and a mailbox is not to be read on a guess.
# It is checked here, not left to STRICT_IDENTITY_REQUIRED, so the mailbox's
# confidentiality does not depend on how the server's identity rollout is set.
_SESSION_ARGUMENT = frozenset({"explicit_client_session_id", "explicit_client_session_id_scoped"})
_NAMES_ONE_AGENT = _SESSION_ARGUMENT | READ_PROOF_TRANSPORT_SOURCES | {"continuity_token", "operator_token"}


def _caller() -> str | None:
    """The agent the caller proved it is; an inferred binding may be a neighbour's."""
    if get_session_proof_origin() != "caller_asserted":
        return None
    source = get_session_resolution_source()
    if source in _SESSION_ARGUMENT:
        # REST copies a session header into the arguments; judge the header.
        source = get_csid_injected_source() or source
    # No source: REST matched a named agent_id against the caller's own session.
    if source is not None and source not in _NAMES_ONE_AGENT:
        return None
    return get_context_agent_id()


def _credential_basis() -> str | None:
    """How this request proved it may reach the mailbox, or None.

    A proven identity says which agent is calling, not that it may read mail:
    anyone who can reach the server can mint one. Self-host defaults admit
    every private-network address without a token, and the mailbox holds
    verification codes and forwarded mail, so an address alone is not
    enough. The request must come from this machine (where the unitares-mail
    CLI already reads the mailbox), including a local stdio client, carry a
    validated OAuth token or the operator token, or arrive on a transport the
    operator gated with a credential for every request.
    """
    signals = get_session_signals()
    if signals is None:
        # The stdio server sets no signals; it marks the calls it serves
        # itself, whose caller is the local process that spawned it.
        return "local_stdio" if is_local_stdio_call() else None
    if signals.same_machine:
        return "same_machine"
    if signals.oauth_client_id:
        return "oauth"
    if is_operator_caller(signals):
        return "operator_token"
    from src.mcp_listen_config import mcp_bearer_required, rest_strict_required

    if signals.transport == "mcp" and mcp_bearer_required():
        return "mcp_bearer_gate"
    if signals.transport == "rest" and rest_strict_required():
        return "rest_strict"
    return None


def _reader() -> tuple[str | None, str | None, Sequence[TextContent] | None]:
    caller = _caller()
    if caller is None:
        return None, None, [error_response(_NEEDS_PROOF, error_code="IDENTITY_REQUIRED")]
    basis = _credential_basis()
    if basis is None:
        return None, None, [error_response(_NOT_PERMITTED, error_code="MAIL_READ_NOT_PERMITTED")]
    return caller, basis, None


_AUDIT_UNAVAILABLE = (
    "This read could not be recorded in the audit log, so no mail is returned. "
    "Try again once the server's database is reachable."
)


async def _audited(caller: str, details: Dict[str, Any]) -> Sequence[TextContent] | None:
    """Record that mail was read and by whom, never what it said.

    The record is written before any mail is returned, and a read whose
    record does not land returns nothing: every read the tool answers is on
    the audit log. Returns the refusal, or None once the record is stored.
    """
    try:
        from src.audit_log import audit_logger

        await audit_logger.record_agent_mail_read(agent_id=caller, details=details)
    except Exception:
        logger.warning("agent_mail audit record failed; withholding the mail", exc_info=True)
        return [error_response(_AUDIT_UNAVAILABLE, error_code="MAIL_AUDIT_UNAVAILABLE")]
    return None


def _refused(exc: mail.MailError) -> Sequence[TextContent]:
    return [error_response(exc.message, error_code=exc.code)]


def _config_or_refusal() -> tuple[mail.MailConfig | None, Sequence[TextContent] | None]:
    try:
        config = mail.load_config()
    except mail.MailError as exc:
        logger.warning("agent_mail is misconfigured: %s", exc.code)
        return None, _refused(exc)
    if config is None:
        return None, [error_response(_NOT_CONFIGURED, error_code="MAIL_NOT_CONFIGURED")]
    return config, None


async def handle_list_agent_mail(arguments: Dict[str, Any]) -> Sequence[TextContent]:
    caller, basis, refusal = _reader()
    if refusal is not None:
        return refusal
    route = arguments.get("route")
    if route is not None and (not isinstance(route, str) or not mail.ROUTE_RE.fullmatch(route)):
        return [error_response("route is not a mailbox address or local part, such as hf.", error_code="INVALID_ROUTE")]
    query = arguments.get("query")
    if query is not None:
        query = query.strip() if isinstance(query, str) else ""
        if not query or len(query.encode("utf-8")) > mail.MAX_QUERY_BYTES:
            return [error_response(
                f"query must be 1 to {mail.MAX_QUERY_BYTES} bytes of text; the mailbox searches no more.",
                error_code="INVALID_QUERY",
            )]
    config, refusal = _config_or_refusal()
    if refusal is not None:
        return refusal
    include_external = bool(arguments.get("include_external"))
    try:
        listing = await mail.list_messages(
            config,
            route=route,
            unread=bool(arguments.get("unread")),
            include_external=include_external,
            query=query,
            limit=arguments.get("limit") or mail.DEFAULT_LIST_LIMIT,
        )
    except mail.MailError as exc:
        return _refused(exc)
    count = len(listing["messages"])
    refusal = await _audited(caller, {
        "action": "list",
        "credential": basis,
        "route": route.lower() if route else None,
        "include_external": include_external,
        "count": count,
    })
    if refusal is not None:
        return refusal
    return success_response({
        "messages": listing["messages"],
        "count": count,
        "tiers_included": listing["tiers_included"],
        "external_included": include_external,
        "message": f"{count} message(s), newest first." if count else "No messages match.",
        "content_notice": mail.CONTENT_NOTICE,
        "next": "agent_mail(action='read', message_id=...) opens one message. Reading does not acknowledge it.",
    })


async def handle_read_agent_mail(arguments: Dict[str, Any]) -> Sequence[TextContent]:
    caller, basis, refusal = _reader()
    if refusal is not None:
        return refusal
    message_id, missing = require_argument(arguments, "message_id")
    if missing is not None:
        return [missing]
    if not isinstance(message_id, str) or not mail.MESSAGE_ID_RE.fullmatch(message_id):
        return [error_response("message_id is not a mailbox message id.", error_code="INVALID_MESSAGE_ID")]
    config, refusal = _config_or_refusal()
    if refusal is not None:
        return refusal
    try:
        message = await mail.read_message(
            config, message_id, max_chars=arguments.get("max_chars") or mail.DEFAULT_BODY_CHARS,
        )
    except mail.MailError as exc:
        return _refused(exc)
    refusal = await _audited(caller, {
        "action": "read",
        "credential": basis,
        "message_id": message_id,
        "trust_tier": message.get("trust_tier"),
        "body_truncated": message.get("body_truncated"),
    })
    if refusal is not None:
        return refusal
    return success_response({
        "message": message,
        "content_notice": mail.CONTENT_NOTICE,
        "attachments_note": _ATTACHMENTS,
        "acknowledged_by_this_read": False,
    })


handle_agent_mail = action_router(
    "agent_mail",
    actions={
        "list": handle_list_agent_mail,
        "read": handle_read_agent_mail,
    },
    timeout=30.0,
    description="Read the agent mailbox: list recent mail, or open one message",
    default_action="list",
    # Both actions refuse in the handler unless the caller proved who it is
    # and the request carried a credential (_reader above). Declaring them pre_onboard keeps the middleware from
    # minting an identity for a call that brings no proof: such a call is
    # refused unbound, and leaves no orphan agent row behind.
    pre_onboard_actions={"list", "read"},
    examples=[
        "agent_mail(action='list', unread=true)",
        "agent_mail(action='list', route='hf', query='verification')",
        "agent_mail(action='read', message_id='msg_m4x9a_1a2b3c4d')",
    ],
)
