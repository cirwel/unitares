"""Request interpretation shared by every HTTP route: trusted-network and
bearer auth checks, session-signal extraction, sticky operator binding, and
query-param coercion. Route modules call these through the module object
(``access._check_http_auth(...)``) so tests can patch one path.

Split out of src/http_api.py (see that module for route registration).
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import ipaddress as _ipaddress
import os
import re
import secrets

from starlette.responses import JSONResponse


from src.logging_utils import get_logger
from src.tool_call_sets import call_set
from src.trusted_networks import (  # noqa: F401  (extra_trusted_networks is re-exported)
    BUILTIN_TRUSTED_NETWORKS,
    extra_trusted_networks,
    from_this_machine,
    is_trusted_address,
)
from src.mcp_listen_config import (
    LOCALHOST_ALLOWED_HOSTS,
    LOCALHOST_ALLOWED_ORIGINS,
    check_mcp_bearer,
    mcp_bearer_required,
    rest_strict_required,
    split_csv_env,
)
from src.dashboard_auth import (
    DASHBOARD_EXPECTED_ORIGIN,
    dashboard_session_authenticated,
    dashboard_session_write_authorized,
)

logger = get_logger(__name__)

# Bound for the session-identity lookup `_explicit_bind_corroboration` makes
# to verify csid ownership. Same order of magnitude as this codebase's other
# Redis-guard budgets (identity_step.py's 500ms) — degrade to "no
# corroboration" on timeout rather than stall a REST call.
_CORROBORATION_LOOKUP_TIMEOUT = 0.5


def _build_http_session_signals(request):
    """Build SessionSignals from an HTTP request.

    The optional ``unitares_peer_pid`` scope key is server-injected by the
    owner-only UDS listener after a kernel ``LOCAL_PEERPID`` lookup.  Preserve
    that signal for the direct REST tool bridge: substrate-attested residents
    use ``POST /v1/tools/call``, not the streamable ``/mcp`` route, so dropping
    it here silently turns an authenticated UDS request back into plain HTTP.

    Only a positive, non-bool integer is accepted.  Request headers never
    participate in this decision; ordinary TCP HTTP remains ``rest``.
    """
    from src.mcp_handlers.context import SessionSignals, detect_client_from_user_agent
    from src.model_harness_provenance import runtime_signal_fields_from_headers

    ua = request.headers.get("user-agent", "")
    runtime_fields = runtime_signal_fields_from_headers(request.headers)
    x_session_id = request.headers.get("X-Session-ID") or request.headers.get("x-session-id")
    peer_pid = getattr(request, "scope", {}).get("unitares_peer_pid")
    if isinstance(peer_pid, bool) or not isinstance(peer_pid, int) or peer_pid <= 0:
        peer_pid = None

    ip_ua_fp = None
    try:
        host = request.client.host if request.client else "unknown"
        import hashlib
        ua_fp = hashlib.md5(ua.encode()).hexdigest()[:6] if ua else "000000"
        from src.mcp_handlers.context import note_ua_fingerprint
        note_ua_fingerprint(ua_fp, ua)
        ip_ua_fp = f"{host}:{ua_fp}"
    except Exception:
        pass

    return SessionSignals(
        x_session_id=x_session_id,
        x_client_id=request.headers.get("x-client-id") or request.headers.get("x-mcp-client-id"),
        ip_ua_fingerprint=ip_ua_fp,
        user_agent=ua,
        client_hint=detect_client_from_user_agent(ua),
        **runtime_fields,
        x_agent_name=request.headers.get("x-agent-name"),
        x_agent_id=request.headers.get("x-agent-id"),
        transport="uds" if peer_pid is not None else "rest",
        peer_pid=peer_pid,
        unitares_operator_token=request.headers.get("x-unitares-operator"),
        same_machine=from_this_machine(getattr(request, "scope", None) or {}),
    )

# ---------------------------------------------------------------------------
# Trusted networks: loopback and the private RFC1918 ranges, plus any the
# operator adds with UNITARES_TRUSTED_NETWORKS. Defined once in
# src/trusted_networks.py so that other server code can ask the same question
# without importing this routes module.
# ---------------------------------------------------------------------------
_TRUSTED_NETWORKS = list(BUILTIN_TRUSTED_NETWORKS)


# ---------------------------------------------------------------------------
# Auth helpers
# ---------------------------------------------------------------------------

def _is_trusted_network(request) -> bool:
    """Check if request originates from a trusted network.

    Reads ``request.client``: the TCP peer, except when that peer is on
    loopback or is the exact main-listener proxy in ``UNITARES_MCP_PROXY_IP``
    (``src/services/mcp_transport_service.py``) and sent X-Forwarded-For,
    where uvicorn has already replaced it with the caller named there. That
    rewrite is what stops a same-host reverse proxy that sets the header from
    passing its callers through on its own loopback address, so the list must
    cover every loopback address trusted here. It does not help a forwarder
    that sets no header (socat, an SSH tunnel), nor an unlisted proxy on a
    trusted network, whose X-Forwarded-For is ignored: their callers ride
    the forwarder's own trust. Front those with UNITARES_REST_STRICT or a
    bearer. A request on the
    public OAuth listener is never trusted: that socket exists to carry the
    public tunnel, so its loopback peer says nothing about the caller.
    """
    if (getattr(request, "scope", None) or {}).get("unitares_public_listener"):
        return False
    client_ip = request.client.host if request.client else None
    if not client_ip:
        return False
    try:
        return is_trusted_address(_ipaddress.ip_address(client_ip))
    except ValueError:
        return False


def _origin_matches(origin: str, pattern: str) -> bool:
    """Match an Origin against an allowlist entry; ``:*`` means any port."""
    if pattern.endswith(":*"):
        prefix = pattern[:-2]
        if origin == prefix:
            return True
        return origin.startswith(prefix + ":") and origin[len(prefix) + 1:].isdigit()
    return origin == pattern


def _header_value(request, name: str) -> str:
    """First value of header ``name``, matched case-insensitively.

    Read from the raw ASGI scope, not ``request.headers``: Starlette's
    ``Headers.get`` lowercases the key but expects the stored names to be
    lowercase already, and the websockets-sansio protocol uvicorn runs for
    ``/ws/eisv`` keeps the client's casing (``Origin``, ``Sec-Fetch-Site``),
    so a lookup there misses them and a security check silently passes.
    """
    raw = (getattr(request, "scope", None) or {}).get("headers")
    if raw:
        want = name.lower().encode("latin-1")
        for key, value in raw:
            if key.lower() == want:
                return value.decode("latin-1")
        return ""
    headers = getattr(request, "headers", None) or {}
    return headers.get(name) or headers.get(name.title()) or ""


def _rebindable_host(host: str) -> bool:
    """True when ``host`` is a DNS name a rebinding page could have used.

    DNS rebinding needs a public, dotted name the attacker resolves first to
    their own server and then to this one. An IP literal resolves to nothing,
    and a dotless name (``localhost``, a Compose service such as
    ``governance-mcp``) is resolved by the local host, not by public DNS. Any
    other name must be listed in ``UNITARES_MCP_ALLOWED_HOSTS``.
    """
    if not host:
        return False
    if any(_origin_matches(host, p) for p in LOCALHOST_ALLOWED_HOSTS):
        return False
    if any(_origin_matches(host, p) for p in split_csv_env("UNITARES_MCP_ALLOWED_HOSTS")):
        return False
    if host.startswith("["):
        name = host[1:host.find("]")] if "]" in host else host
    else:
        name = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    try:
        _ipaddress.ip_address(name)
        return False
    except ValueError:
        pass
    return "." in name or not name


def _foreign_browser_request(request) -> bool:
    """True when a browser may have sent this on behalf of a foreign page.

    The trusted-network bypass is ambient authority: it trusts the source
    address, and a browser on the operator's machine sends from loopback (or,
    under Docker, from the bridge gateway) no matter which page asked.
    Without this check any web page could drive ``POST /v1/tools/call`` with a
    CORS-simple ``text/plain`` body (the handler parses JSON regardless of
    content type) and read ``/ws/eisv`` outright, since WebSockets get no CORS
    protection. Browsers always send Origin on POST and on WebSocket
    handshakes, so a disallowed Origin removes the bypass.

    A DNS rebinding page's same-origin GETs carry no Origin and, over plain
    http, no ``Sec-Fetch-*`` either; only its Host gives it away. So the Host
    must not be a rebindable name (see :func:`_rebindable_host`); otherwise a
    rebound page could read the dashboard, which embeds the API token.

    The Host rule cannot tell a rebound page from a script, so it applies to
    every caller: a client addressing the server by a dotted hostname needs
    that host in ``UNITARES_MCP_ALLOWED_HOSTS`` (or a bearer). Clients using
    an IP, ``localhost`` or a Compose service name are unaffected. The
    allowlists are the ones ``/mcp`` already uses (localhost plus
    ``UNITARES_MCP_ALLOWED_ORIGINS`` / ``UNITARES_MCP_ALLOWED_HOSTS``) plus the
    dashboard's passkey origin. The opaque ``null`` origin is never accepted
    here: sandboxed iframes on any site send it.
    """
    def header(name: str) -> str:
        return _header_value(request, name)

    if _rebindable_host(header("host")):
        return True
    origin = header("origin")
    if origin:
        allowed = list(LOCALHOST_ALLOWED_ORIGINS)
        allowed += split_csv_env("UNITARES_MCP_ALLOWED_ORIGINS")
        if DASHBOARD_EXPECTED_ORIGIN:
            allowed.append(DASHBOARD_EXPECTED_ORIGIN)
        return not any(_origin_matches(origin, p) for p in allowed if p != "null")
    # No Origin: a navigation or a non-browser client. A browser still labels
    # cross-site fetches to trustworthy origins, so refuse those.
    return header("sec-fetch-site").lower() == "cross-site"


def _http_unauthorized():
    return JSONResponse(
        {
            "success": False,
            "error": "Unauthorized",
            "hint": "Sign in at /auth/signin or provide a valid bearer token. Tokens come from UNITARES_MCP_BEARER_TOKENS (hosted) or UNITARES_HTTP_API_TOKEN (local).",
        },
        status_code=401,
    )


def _bearer_from_header(auth: str | None) -> str | None:
    """Extract ``<tok>`` from an ``Authorization: Bearer <tok>`` header."""
    if not auth or not isinstance(auth, str):
        return None
    if not auth.lower().startswith("bearer "):
        return None
    return auth.split(" ", 1)[1].strip()


def _dashboard_session_http_authorized(request) -> bool:
    """Authorize a dashboard-cookie request for this HTTP method.

    Safe reads need only the validated session. Unsafe methods additionally
    require the exact configured dashboard Origin and the non-simple CSRF
    header. Bearer and trusted-network callers are evaluated on their own
    paths and never inherit these browser-cookie requirements.
    """
    if not dashboard_session_authenticated(request):
        return False
    method = str(getattr(request, "method", "GET") or "GET").upper()
    if method in {"GET", "HEAD", "OPTIONS"}:
        return True
    origin = _header_value(request, "origin")
    return (
        bool(DASHBOARD_EXPECTED_ORIGIN)
        and bool(origin)
        and secrets.compare_digest(origin, DASHBOARD_EXPECTED_ORIGIN)
        and dashboard_session_write_authorized(request)
    )


# A browser cannot set headers on a ``WebSocket`` handshake, but it can offer
# subprotocols, and ``Sec-WebSocket-Protocol`` is a header: it is not part of
# the request line, so it never reaches uvicorn's handshake log or an edge
# proxy's URL log the way ``?token=`` did. The client offers the marker plus
# ``<marker>.<base64url(token)>`` (base64url because a subprotocol must be an
# RFC 7230 token); the server selects the marker, so the credential is never
# echoed back in the response.
WS_BEARER_SUBPROTOCOL = "unitares.bearer"
_WS_BEARER_PREFIX = WS_BEARER_SUBPROTOCOL + "."


def _offered_subprotocols(websocket) -> list[str]:
    """The client's offered subprotocols, one per entry.

    ASGI says ``scope["subprotocols"]`` is already a list of names, but
    uvicorn's ``websockets-sansio`` implementation (the one the server runs)
    passes the raw header value through, so a single entry can still be
    ``"a, b"``. Split defensively.
    """
    scope = getattr(websocket, "scope", None) or {}
    out: list[str] = []
    for raw in scope.get("subprotocols") or ():
        if isinstance(raw, str):
            out.extend(p.strip() for p in raw.split(",") if p.strip())
    return out


def _bearer_from_subprotocols(websocket) -> str | None:
    """Extract the bearer a browser offered as a ``Sec-WebSocket-Protocol`` entry."""
    for proto in _offered_subprotocols(websocket):
        if not proto.startswith(_WS_BEARER_PREFIX):
            continue
        encoded = proto[len(_WS_BEARER_PREFIX):]
        if not encoded:
            return None
        try:
            return base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError, ValueError):
            return None
    return None


def ws_accept_subprotocol(websocket) -> str | None:
    """The subprotocol to select on accept: the marker, if the client offered it.

    A browser that offers subprotocols fails the connection when the server
    selects none, so the marker has to be echoed whenever it was sent.

    Clients must offer the bare marker (``unitares.bearer``) explicitly
    alongside the credential entry (``unitares.bearer.<base64token>``); a
    client that sends only the credential form will receive no subprotocol
    selection and most browsers will close the connection.
    """
    offered = _offered_subprotocols(websocket)
    return WS_BEARER_SUBPROTOCOL if WS_BEARER_SUBPROTOCOL in offered else None


def _check_ws_auth(websocket, *, http_api_token: str | None) -> bool:
    """Bearer token auth for WebSocket endpoints.

    Same posture as :func:`_check_http_auth` — hosted mode (``UNITARES_MCP_BEARER_TOKENS``)
    requires a valid bearer with no IP bypass; the legacy/local posture keeps the
    trusted-network bypass and then gates on ``UNITARES_HTTP_API_TOKEN``.

    Browsers cannot set request headers on a ``WebSocket``, so the bearer rides
    in a ``Sec-WebSocket-Protocol`` entry (``unitares.bearer.<base64token>``;
    see ``WS_BEARER_SUBPROTOCOL`` and ``_bearer_from_subprotocols``).
    Non-browser clients may use the ``Authorization`` header directly.
    A DB-validated passkey session is also accepted in local posture when the
    browser supplies the exact RP Origin.

    Query-string tokens (``?token=…``) are explicitly not read: uvicorn logs
    the handshake request line including the query string, so any token placed
    there would be written to the server log on every connect. The
    ``QuerySecretRedactionFilter`` in ``log_redaction.py`` catches any
    credential that reaches the log as a defense-in-depth measure.

    Without this check, ``/ws/eisv`` was the only route on the server with no
    auth at all: over the tunnel ``GET /v1/residents`` answered 401 while the
    WebSocket handshake answered 101 and streamed the full governance feed
    (agent ids, EISV, risk, verdicts, and Lumen's raw sensor payload) to any
    unauthenticated caller.
    """
    tok = _bearer_from_header(
        websocket.headers.get("authorization") or websocket.headers.get("Authorization")
    ) or _bearer_from_subprotocols(websocket)

    # Strict posture: bearer, or a validated session from our exact RP origin.
    #
    # Same operator decision as _check_http_auth, with the Origin pin the
    # local branch below already applies: WebSockets receive no CORS
    # protection and sibling subdomains are same-site, so a cookie alone is
    # not sufficient evidence on this transport.
    if rest_strict_required():
        # Guarded for the same reason as _check_http_auth: an unconfigured
        # allowlist makes check_mcp_bearer answer True for everyone.
        if mcp_bearer_required() and check_mcp_bearer(f"Bearer {tok}" if tok else None):
            return True
        if dashboard_session_authenticated(websocket):
            origin = websocket.headers.get("origin") or websocket.headers.get("Origin")
            return bool(origin) and secrets.compare_digest(
                origin, DASHBOARD_EXPECTED_ORIGIN
            )
        return False

    # Legacy / local posture. Keep explicit tokens as break-glass, then allow
    # a DB-validated cookie only from our exact RP origin (WebSockets do not
    # receive CORS protection and sibling subdomains are same-site).
    if tok and http_api_token and secrets.compare_digest(tok, http_api_token):
        return True
    if dashboard_session_authenticated(websocket):
        origin = websocket.headers.get("origin") or websocket.headers.get("Origin")
        return bool(origin) and secrets.compare_digest(origin, DASHBOARD_EXPECTED_ORIGIN)

    # Trusted networks (loopback, RFC1918, UNITARES_TRUSTED_NETWORKS) stay
    # unauthenticated in local posture, except for a foreign browser page.
    if _is_trusted_network(websocket) and not _foreign_browser_request(websocket):
        return True
    # An unset local token is deny, not "gate disabled". Passkey sessions and
    # trusted-network access above remain usable after deliberate token removal.
    return False


def _check_http_auth(
    request, *, http_api_token: str | None, allow_trusted_network: bool = True
) -> bool:
    """Bearer token auth for HTTP endpoints.

    Strict mode — selected by ``UNITARES_REST_STRICT``, which defaults to
    whether ``UNITARES_MCP_BEARER_TOKENS`` is configured: a valid MCP bearer or
    a DB-validated dashboard session is required and the trusted-network bypass
    does **not** apply. This closes a real gap: the
    trusted set includes every RFC1918 range (10/8, 192.168/16, 172.16/12) plus
    any UNITARES_TRUSTED_NETWORKS entries, so a hosted server behind a cloud
    proxy (source IP typically ``10.x``) would otherwise bypass auth on the
    write path. Same token, same
    rule, both transports.

    Local / self-host default — no MCP bearer configured: trusted networks
    bypass, while the rest require either ``UNITARES_HTTP_API_TOKEN`` or a
    DB-validated passkey session. An unset local token fails closed.
    """
    # Strict posture: a bearer or a validated passkey session; no IP bypass.
    #
    # The session is admitted here by operator decision (2026-08-28). It is a
    # DB-validated, revocable credential — strictly stronger evidence than the
    # source-IP check that satisfies local posture — and without it strict
    # posture has no browser story at all: a navigation cannot set an
    # Authorization header, so the dashboard was unusable by anyone, signed in
    # or not. The trusted-network bypass stays off, which is the gap this
    # branch exists to close (a hosted proxy's source IP is typically 10.x).
    # mcp_bearer_required() guards the bearer check because check_mcp_bearer
    # returns True when NO allowlist is configured ("gate off") — correct for
    # the /mcp gate it was written for, catastrophic here: strict posture with
    # no bearer set would authenticate every caller. Before these two
    # predicates were separable that state was unreachable; now it is one
    # UNITARES_REST_STRICT=1 away, so it is checked explicitly.
    if rest_strict_required():
        auth = request.headers.get("authorization") or request.headers.get("Authorization")
        if mcp_bearer_required() and check_mcp_bearer(auth):
            return True
        return _dashboard_session_http_authorized(request)

    # Legacy / local posture: trusted network -> bearer -> validated session.
    # A foreign browser page loses the network bypass but can still present
    # a bearer or session below.
    if allow_trusted_network and _is_trusted_network(request) and not _foreign_browser_request(request):
        return True
    auth = request.headers.get("authorization") or request.headers.get("Authorization")
    token = _bearer_from_header(auth)
    if token and http_api_token and secrets.compare_digest(token, http_api_token):
        return True
    if _dashboard_session_http_authorized(request):
        return True
    # Fail closed when UNITARES_HTTP_API_TOKEN is unset. Removing the token is
    # a deliberate lockout of non-session, non-trusted clients—not cleanup.
    return False


# ---------------------------------------------------------------------------
# Read-only keys (operator decision 2026-10-27, KG 2026-10-27T19:26:49.785412)
# ---------------------------------------------------------------------------
# A client that only reads, such as the operator hub's timeline, holds a key
# that cannot write. The server keeps only its digest: UNITARES_READ_ONLY_TOKENS
# lists ``sha256:<64 hex>`` entries, comma-separated, so the service
# environment carries no secret (the pattern of src/http_agent_tokens.py).
# Generate a key with ``openssl rand -hex 32`` and list ``sha256(key)``.
# Only the routes that call _check_read_auth / _check_ws_read_auth accept one:
# GET /v1/timeline and the /ws/eisv stream. Every other route, through
# _check_http_auth or _check_ws_auth, refuses it as it would any unknown
# token. A malformed entry disables every read-only key (fail closed) and logs
# an error. Unset (the default), nothing changes.

READ_ONLY_TOKENS_ENV = "UNITARES_READ_ONLY_TOKENS"
READ_ONLY_TOKEN_MIN_LENGTH = 32
_READ_ONLY_DIGEST_RE = re.compile(r"sha256:([0-9a-f]{64})")


def read_only_token_digests() -> list[bytes]:
    """Read the read-only key digests (``sha256:<64 hex>``, comma-separated); a malformed entry disables them all."""
    raw = os.getenv(READ_ONLY_TOKENS_ENV, "")
    digests = []
    for position, entry in enumerate((part.strip() for part in raw.split(",")), start=1):
        if not entry:
            continue
        match = _READ_ONLY_DIGEST_RE.fullmatch(entry)
        if not match:
            logger.error(
                "%s entry %d is not sha256:<64 lowercase hex>; every read-only key is disabled",
                READ_ONLY_TOKENS_ENV,
                position,
            )
            return []
        digests.append(bytes.fromhex(match.group(1)))
    return digests


def _read_only_token_valid(token: str | None) -> bool:
    if not token or len(token) < READ_ONLY_TOKEN_MIN_LENGTH:
        return False
    presented = hashlib.sha256(token.encode("utf-8")).digest()
    matched = False
    for known in read_only_token_digests():
        # Compare every entry, so timing does not say which one matched.
        matched |= secrets.compare_digest(presented, known)
    return matched


def _check_read_auth(request, *, http_api_token: str | None) -> bool:
    """Auth for a read-only REST route: whatever _check_http_auth accepts, or a read-only key."""
    if _check_http_auth(request, http_api_token=http_api_token):
        return True
    auth = request.headers.get("authorization") or request.headers.get("Authorization")
    return _read_only_token_valid(_bearer_from_header(auth))


def _check_ws_read_auth(websocket, *, http_api_token: str | None) -> bool:
    """Auth for a read-only WebSocket: whatever _check_ws_auth accepts, or a read-only key."""
    if _check_ws_auth(websocket, http_api_token=http_api_token):
        return True
    token = _bearer_from_header(
        websocket.headers.get("authorization") or websocket.headers.get("Authorization")
    ) or _bearer_from_subprotocols(websocket)
    return _read_only_token_valid(token)


async def _extract_client_session_id(
    request, *, refresh_pin_ttl: bool = True
) -> tuple[str, bool]:
    """
    Stable per-client session id for HTTP callers, plus whether the CALLER
    actually asserted it.
    Uses SessionSignals + derive_session_key() for unified derivation.
    Falls back to legacy logic if signals unavailable.

    Returns ``(client_session_id, is_caller_asserted)``.

    ``is_caller_asserted`` is read from `get_session_proof_origin()`, not
    re-derived here — `derive_session_key` -> `_mark()`
    (`identity/session.py`) already single-sources this classification
    across its full priority ladder, and an earlier version of this
    function that approximated it locally (``result == ip_ua_fp and not
    x_session_id``) got it wrong for a real branch: an onboard-PIN hit
    (`_mark("pinned_onboard_session")`, step 7) resolves to a stable,
    non-fingerprint value with no ``x_session_id`` present, so the local
    approximation read it as caller-asserted — but `_mark()` itself
    classifies a pin hit as ``server_inferred`` (it is NOT in
    ``_CALLER_ASSERTED_SOURCES``): the pin is keyed on IP+UA fingerprint,
    which the docstring on `_extract_base_fingerprint` notes is shared
    across unrelated callers behind the same proxy pool or UA string, so
    treating a pin hit as proof would let one caller's identity claim ride
    another caller's recent onboard. Found via a codex review probing that
    exact case against this file's own test suite.
    """
    from src.mcp_handlers.context import get_session_proof_origin
    from src.mcp_handlers.identity.handlers import derive_session_key

    signals = _build_http_session_signals(request)
    x_session_id = signals.x_session_id
    ip_ua_fp = signals.ip_ua_fingerprint

    if refresh_pin_ttl:
        result = await derive_session_key(signals)
    else:
        result = await derive_session_key(signals, refresh_pin_ttl=False)
    is_caller_asserted = get_session_proof_origin() == "caller_asserted"

    # If derive_session_key returned the raw IP:UA fingerprint (no pin found),
    # and there's no explicit session header, generate a unique ID so REST
    # clients without session headers get distinct identities per request chain.
    if result == ip_ua_fp and not x_session_id:
        try:
            if hasattr(request, "state") and hasattr(request.state, "governance_client_id"):
                return str(getattr(request.state, "governance_client_id")), False
        except Exception:
            pass
        import uuid as _uuid
        unique_id = str(_uuid.uuid4())[:12]
        try:
            host = request.client.host if request.client else "unknown"
            return f"http:{host}:{unique_id}", False
        except Exception:
            return f"http:unknown:{unique_id}", False

    return result, is_caller_asserted


_HTTP_PREBIND_SKIP_TOOLS = {
    "identity",
    "start_session",
    "bind_session",
    # Diagnostic reads use the standard pre_onboard read path so an
    # explicitly supplied session can resolve on REST as it does on MCP.
    "list_tools",
    "describe_tool",
    "debug_request_context",
    # These are not public tool names. Do not attach an inferred caller
    # to their refusal. The registered admin actions still resolve proof.
    "get_connection_status",
    "server_info",
}


def _skips_http_prebind(tool_name: str) -> bool:
    """Whether a REST call skips prebind, judged on the call it dispatches to.

    REST sees the name the caller invoked. An alias of a skipped tool is the
    same call, so an alias of `start_session` would skip exactly as it does.
    Matching the invoked name alone pre-bound `start_session(force_new=true)`
    to a sticky-cached agent that the canonical call never touches.

    A name that resolves to no registered tool also skips: dispatch will
    refuse it, and pre-binding could otherwise consult or write sticky
    session state for a call that can never run (every pruned name lands
    here, including the retired `onboard` spelling).
    """
    if tool_name in _HTTP_PREBIND_SKIP_TOOLS:
        return True
    from src.mcp_handlers.tool_stability import resolve_tool_alias

    canonical, _alias = resolve_tool_alias(tool_name)
    if canonical in _HTTP_PREBIND_SKIP_TOOLS:
        return True
    from src.mcp_handlers.decorators import get_tool_registry

    registry = get_tool_registry()
    return tool_name not in registry and canonical not in registry


async def _explicit_bind_corroboration(arguments: dict) -> str:
    """Classify what *else* a caller offered alongside a declared ``agent_id``.

    Exists so the gate can answer one question with data instead of
    estimation: if the explicit-``agent_id`` path required corroborating
    proof, which live callers would still bind?

      * ``csid``  — a caller-asserted ``client_session_id`` that resolves to
        the SAME ``agent_id`` being claimed.
      * ``token`` — ``continuity_token`` that verifies AND names this same
        ``agent_id`` — same-live-process rebind proof.
      * ``none``  — the uuid and nothing else.

    ``none`` is the population a corroboration requirement turns away, and
    therefore the whole cost of tightening this path.

    Both proof kinds need TWO checks, not one — proof of *something* is not
    proof of *this agent_id*:

    1. A present ``client_session_id`` is not by itself caller proof:
       `_inject_http_client_session` (http_routes/tools.py) synthesizes one
       into ``arguments`` for every REST call that doesn't already carry
       one, so presence alone is satisfied by every request regardless of
       what the caller actually sent — the identical argument-presence trap
       PR #608 and the strict-identity gate docstring both warn about ("DO
       NOT TRUST client_session_id FOR AUTH"). `get_csid_transport_injected()`
       is the server's own record of which case this request is; a
       transport-injected id is server-inferred and must not count.
    2. A caller-asserted ``client_session_id`` is STILL not proof of THIS
       claim: it proves the caller completed some onboard, not that the
       onboard was for the ``agent_id`` in this call. Found via a codex
       review that reproduced it directly: an attacker's own real session
       plus `agent_id=<victim uuid>` would otherwise corroborate — a
       confused-deputy bypass one level up from the token branch's, and
       just as real, since a caller always has cheap access to a real
       session of their own. `resolve_session_identity` (the codebase's
       single identity-resolution function, `persist=False` so this check
       creates nothing) must resolve the session to the SAME uuid.
    3. Equality with the claimed uuid is STILL not proof, for the legacy
       ``agent-{uuid[:12]}`` session-id form specifically: it is a pure
       function of the public uuid alone (the keyed form that
       `make_client_session_id` now issues is not; `identity/stable_session.py`)
       — the exact prefix-bind hijack a prior KG finding
       (2026-04-20) and #802 already named, mitigated elsewhere only by a
       fingerprint check this codebase deliberately defaults to `log`, not
       `strict` (co-resident localhost clients legitimately share IP+UA).
       A caller who merely KNOWS the uuid — the entire threat this gate
       exists to require more than — can compute this value with no
       session of their own, so it must never corroborate here regardless
       of what it resolves to. Caught by a third codex review; sentinel
       (#1568) sends no `agent_id` on this path at all, so excluding this
       form costs it nothing.
    4. A resolution that FAILED must not corroborate merely because it
       carries a matching ``agent_uuid``. `_substrate_http_reject`
       (`identity/resolution.py`) returns exactly that shape —
       ``resume_failed=True`` + the REJECTED uuid — for a substrate-anchored
       resident resumed over HTTP instead of its attested UDS socket; a
       third codex review caught that the equality check alone reads a
       refusal as a match.

    The ``continuity_token`` branch needs the matching discipline for the
    same reason: `proven_token_agent_uuid` performs the HMAC signature
    verification single-sourced in `identity/session.py` and applies the one
    freshness rule (`UNITARES_EXPIRED_TOKENS`), but a
    token only corroborates when it ALSO verifies AND the uuid it embeds
    matches the ``agent_id`` being claimed — otherwise a caller could
    corroborate agent A's uuid with a valid token for agent B. It has no
    canonical-form problem: a token is signed, never a deterministic
    function of the uuid alone.

    The session lookup added for check 2 is the first non-trivial I/O this
    function performs — bounded to `_CORROBORATION_LOOKUP_TIMEOUT` so an
    unresponsive Redis/Postgres degrades this call to "none" (fall through,
    same as an unresolvable claim) rather than stalling every REST call
    that names an explicit agent_id, matching this codebase's established
    `asyncio.wait_for`-guarded-degrade pattern for exactly this dependency
    (see CLAUDE.md "Substrate Tax", `identity_step.py`'s Redis guards).
    """
    if not isinstance(arguments, dict):
        return "none"
    claimed_agent_id = arguments.get("agent_id")
    client_session_id = arguments.get("client_session_id")
    if isinstance(client_session_id, str) and client_session_id:
        from src.mcp_handlers.context import get_csid_transport_injected
        from src.mcp_handlers.identity.session import normalize_client_session_id

        # Normalize BEFORE comparing for the canonical-form exclusion, not
        # after: comparing the raw value and resolving the normalized one
        # let a whitespace-padded canonical id (`"  agent-<uuid12>  "`)
        # dodge the exclusion check and still resolve to the forgeable
        # canonical session key — found live by a fourth codex review.
        normalized = normalize_client_session_id(client_session_id)

        # Only the legacy agent-{uuid12} form is a function of the public uuid;
        # the keyed form (identity/stable_session.py) is not computable from it
        # and corroborates through resolve like any session the caller holds.
        is_canonical_prefix_form = False
        if normalized and isinstance(claimed_agent_id, str) and len(claimed_agent_id) >= 12:
            from src.mcp_handlers.identity.stable_session import classify

            is_canonical_prefix_form = (
                classify(normalized) == "legacy"
                and normalized == f"agent-{claimed_agent_id[:12]}"
            )

        if not get_csid_transport_injected() and not is_canonical_prefix_form:
            from src.mcp_handlers.identity.credential_issuance import is_inferred_session_key
            from src.mcp_handlers.identity.handlers import resolve_session_identity

            if normalized and not is_inferred_session_key(normalized):
                try:
                    resolved = await asyncio.wait_for(
                        resolve_session_identity(normalized, persist=False, resume=True),
                        timeout=_CORROBORATION_LOOKUP_TIMEOUT,
                    )
                except Exception as exc:
                    logger.debug(
                        "[ATTEST] csid corroboration lookup failed/timed out: %s", exc
                    )
                    resolved = None
                if (
                    resolved
                    and not resolved.get("created")
                    and not resolved.get("resume_failed")
                    and not resolved.get("error")
                    and resolved.get("agent_uuid") == claimed_agent_id
                ):
                    return "csid"
    continuity_token = arguments.get("continuity_token")
    if isinstance(continuity_token, str) and continuity_token:
        from src.mcp_handlers.identity.session import proven_token_agent_uuid

        token_agent_uuid = proven_token_agent_uuid(continuity_token, route="http_claim")
        if token_agent_uuid and token_agent_uuid == claimed_agent_id:
            return "token"
    return "none"


def _looks_like_uuid(value: object) -> bool:
    """Shape check only (36 chars, 4 hyphens) — no lookup, no verification.

    Single-sourced so a downstream consumer's "is this UUID-shaped, or a
    legacy handle" branch stays in lockstep with what actually reaches the
    explicit-bind path.
    """
    return (
        isinstance(value, str)
        and len(value) == 36
        and value.count("-") == 4
    )


def looks_like_uuid(value: object) -> bool:
    """Public UUID shape check (36 chars, 4 hyphens) — no lookup, no verification."""
    return _looks_like_uuid(value)


async def _bind_explicit_http_agent(arguments: dict) -> str | None:
    explicit_agent_id = arguments.get("agent_id")
    if not _looks_like_uuid(explicit_agent_id):
        return None

    # GATE — armed 2026-08-24. This branch used to accept an identity on the
    # caller's word: the test above is a *shape* check (36 chars, 4 hyphens),
    # not a lookup, and it ran first in `_resolve_http_prebind`, ahead of the
    # operator token and the sticky binding. A resolution that succeeded here
    # meant the strict-identity gate downstream never saw a miss, so it never
    # emitted its typed refusal — the surface the trust-anchor audit is scoped
    # to. Corroboration turns the shape check into a proof check: a bare uuid
    # is a payload field (who this call is *about*), not a credential (who is
    # *asking*), and must not be treated as the latter.
    #
    # This ran as an observation-only canary (PR #1566) per the fleet rule
    # that a gate needs a wired canary before it is armed. Precondition:
    # sentinel was the one caller measured relying on the bare-uuid path
    # (#1565) and was fixed to bind by CSID instead (#1568).
    #
    # ⛔ The canary's own reading is NOT the evidence for this arming. The
    # instrument it ran with (this PR's first draft) counted a
    # transport-injected `client_session_id` as corroboration — and the
    # transport injects one into EVERY REST call missing it — so its
    # "298,573 calls, 100% csid, 0% none" measured the transport's own
    # filler, not caller behaviour. It also, in the draft one round later,
    # counted ANY real session as corroboration for ANY claimed agent_id —
    # not just the caller's own — so even a corrected re-run of that count
    # would still have overstated how many callers were actually proving
    # THIS claim. Both fixed same PR (see this function's docstring and
    # `_explicit_bind_corroboration`'s), but not re-measured against live
    # traffic before arming: closing a live impersonation bypass took
    # priority over waiting out a second canary window. The only population
    # this can newly refuse under the corrected classifier is a caller
    # offering NEITHER a caller-asserted client_session_id (body or header)
    # that resolves to THIS agent_id NOR a token that verifies and names
    # THIS agent_id — i.e. no proof of any kind that this claim is theirs,
    # which is the exact case #1565 already proved sentinel does not fall
    # into (sentinel binds by its own CSID naming its own uuid).
    corroboration = await _explicit_bind_corroboration(arguments)

    # Deliberately NOT logged: the uuid itself, at any length. A prefix is
    # still an identity fragment, and this line is meant to be safe to leave
    # on in a live server and safe to read in a shared log.
    logger.info(
        "[ATTEST] explicit_agent_id bind corroboration=%s tool_arg_keys=%d",
        corroboration,
        len(arguments) if isinstance(arguments, dict) else 0,
    )

    if corroboration == "none":
        # No lookup, no proof of ownership — fall through to the next
        # resolution step (operator token, sticky binding, session binding)
        # exactly as an unrecognized shape does. If none of those resolve
        # either, the strict-identity gate downstream emits its typed
        # identity_required refusal.
        return None

    from src.mcp_handlers.context import (
        get_csid_injected_source,
        set_credential_proof_uuid,
        set_session_proof_origin,
        set_session_resolution_source,
        update_context_agent_id,
    )

    update_context_agent_id(explicit_agent_id)
    set_session_proof_origin("caller_asserted")
    if corroboration == "token":
        set_session_resolution_source("continuity_token")
        set_credential_proof_uuid(explicit_agent_id)
    else:
        set_session_resolution_source(
            get_csid_injected_source() or "explicit_client_session_id"
        )
    return explicit_agent_id


def _preserve_explicit_target(arguments: dict, resolved_uuid: str) -> None:
    """Stamp the resolved identity as the call target ONLY if none was asked for.

    Every prebind path resolves two different things at once: WHO is calling
    (the context binding, which authorizes) and WHAT the call is about (the
    ``agent_id`` argument, which selects). They coincide for the common
    self-read, so writing the resolved uuid into ``arguments`` was harmless
    there and wrong whenever a caller named a target — the read came back for
    the caller instead, under a `success` envelope, with the response's own
    ``agent_id`` field quietly reading the substituted identity.

    A caller that names no target still gets the resolved identity stamped, so
    the self-read path is unchanged.
    """
    if not arguments.get("agent_id"):
        arguments["agent_id"] = resolved_uuid
        from src.mcp_handlers.context import mark_agent_id_middleware_injected
        mark_agent_id_middleware_injected(True)


async def _resolve_http_operator(arguments: dict, signals) -> str | None:
    from src.mcp_handlers.context import (
        set_session_proof_origin,
        set_session_resolution_source,
        update_context_agent_id,
    )
    from src.mcp_handlers.identity.operator import resolve_operator_identity

    try:
        operator_identity = await resolve_operator_identity(signals)
    except Exception as exc:
        logger.warning("[OPERATOR] identity resolution failed: %s", exc)
        return None
    if not operator_identity:
        return None
    agent_uuid = operator_identity["agent_uuid"]
    update_context_agent_id(agent_uuid)
    # Bind the CALLER, do not retarget the CALL. Overwriting a caller-supplied
    # agent_id here answered a question about agent X with agent Y's state and
    # said nothing about it — the silent-substitution shape invariant 1 exists
    # to forbid. It only bit a NON-uuid-shaped agent_id, because
    # _bind_explicit_http_agent returns early on the uuid shape and never
    # reaches this branch; a structured handle
    # (`Claude_Code_<date>_<uuid8>`) fell straight through. Since #1533 a
    # read-state response reports `agent_id` AS that handle, so a caller
    # round-tripping the field it was just handed was exactly the caller that
    # got silently redirected to itself.
    _preserve_explicit_target(arguments, agent_uuid)
    set_session_resolution_source("operator_token")
    set_session_proof_origin("caller_asserted")
    return agent_uuid


async def _consult_http_sticky_binding(arguments: dict, signals):
    from src.mcp_handlers.context import (
        set_session_proof_origin,
        set_session_resolution_source,
        update_context_agent_id,
    )
    from src.mcp_handlers.middleware.identity_step import (
        consult_sticky_binding,
        sticky_resolution_source,
    )

    try:
        consult = await consult_sticky_binding(
            signals, arguments, redis_recovery=False
        )
        if consult.binding is None:
            return None, consult
        cached = consult.binding
        update_context_agent_id(cached.agent_uuid)
        # Same split as the operator path: a sticky binding says who the
        # transport belongs to, never what the caller asked about. This one is
        # strictly worse when it retargets — proof_origin is
        # "server_inferred", so it silently substituted an identity the caller
        # never asserted at all.
        _preserve_explicit_target(arguments, cached.agent_uuid)
        set_session_resolution_source(sticky_resolution_source(cached))
        set_session_proof_origin("server_inferred")
        return cached.agent_uuid, consult
    except Exception as exc:
        logger.debug("[STICKY-REST] cache check failed: %s", exc)
        return None, None


def _cache_http_resolution(
    consult,
    resolved: dict,
    agent_uuid: str,
    session_key: str,
) -> None:
    writeback_key = (
        consult.transport_key if (consult and consult.cacheable) else None
    )
    if not writeback_key:
        return
    try:
        from src.mcp_handlers.middleware.identity_step import update_transport_binding

        update_transport_binding(
            writeback_key,
            agent_uuid,
            session_key,
            source="rest",
            original_session_source=resolved.get("source") or "rest_resolution",
        )
    except Exception as exc:
        logger.debug("[STICKY-REST] cache update failed: %s", exc)


async def _touch_http_session_activity(
    session_key: str,
    agent_uuid: str,
) -> None:
    from src.mcp_handlers.identity.session import oauth_bare_key_disallowed
    if oauth_bare_key_disallowed(session_key):
        return
    for attempt in range(2):
        try:
            from src.db import get_db

            await get_db().update_session_activity(session_key)
            return
        except Exception as exc:
            if attempt == 0:
                await asyncio.sleep(0.05)
            else:
                logger.warning(
                    "[REST-SESSION] TTL update failed for agent %s...: %s",
                    agent_uuid[:8],
                    exc,
                )


def _record_unbound_resolution(
    resolved,
    arguments: dict,
    token_agent_uuid: str | None,
    *,
    caller_sent_session_id: bool,
) -> None:
    """Keep why the resolver bound nothing, for the REST strict gate and the
    unbound metrics read.

    The prebind returns only "no binding", but the refusal a required call
    then gets depends on the cause: a session miss, a hijack-guard rejection,
    a substrate resident over HTTP, or a server-side failure (see
    identity_bootstrap.unbound_call_refusal), and so does the recovery an
    unbound read offers (core.unbound_metrics_payload). The MCP identity
    step records the same shape for its own resolver result.

    ``caller_sent_session_id`` comes from
    identity_bootstrap.caller_sent_usable_session_id, the one rule the MCP
    middleware applies too. It normalizes the id first, so an invalid id
    counts as not sent whether it is judged before or after the derivation
    drops it.
    """
    from src.mcp_handlers.context import set_unbound_resolution
    from src.mcp_handlers.identity_bootstrap import unbound_resolution_record

    set_unbound_resolution(
        unbound_resolution_record(
            resolved,
            token_failed_verification=bool(
                arguments.get("continuity_token") and not token_agent_uuid
            ),
            caller_sent_session_id=caller_sent_session_id,
        )
    )


async def _resolve_http_session_binding(
    tool_name: str,
    arguments: dict,
    signals,
    consult,
) -> str | None:
    from src.mcp_handlers.context import (
        get_csid_injected_source,
        get_session_resolution_source,
        set_session_resolution_source,
        update_context_agent_id,
    )
    from src.mcp_handlers.identity.handlers import (
        derive_session_key,
        resolve_session_identity,
    )
    from src.mcp_handlers.identity.session import proven_token_agent_uuid

    # Whether the caller itself sent a usable client_session_id. One that
    # normalizes to nothing (blank, whitespace, symbols only) is dropped by
    # the derivation and never looked up, so it is not "an id that names no
    # identity"; the caller gets the no-id recovery, as for an omitted one.
    from src.mcp_handlers.identity_bootstrap import (
        caller_sent_usable_session_id,
        centralized_inferred_gate_policy,
        is_strict_identity_required,
        is_unproven_for_centralized_gate,
        resolve_caller_proof_exemption,
    )

    caller_sent_session_id = caller_sent_usable_session_id(arguments)
    _centralized_policy = (
        centralized_inferred_gate_policy(tool_name, arguments)
        if is_strict_identity_required()
        else None
    )
    # The derivation stamps the source that won. Clear the slot first so the
    # value read below is this derivation's, never one left by the
    # transport's own derivation in _inject_http_client_session. Also clear any
    # request-scoped exemption memo so each prebind computes a fresh decision.
    from src.mcp_handlers.context import (
        set_caller_proof_exemption,
        set_verified_token_proof_uuid,
    )

    set_session_resolution_source(None)
    set_caller_proof_exemption(None)
    set_verified_token_proof_uuid(None)
    if _centralized_policy is not None:
        session_key = await derive_session_key(
            signals, arguments, refresh_pin_ttl=False
        )
    else:
        session_key = await derive_session_key(signals, arguments)
    derived_source = get_session_resolution_source()
    token_agent_uuid = proven_token_agent_uuid(
        arguments.get("continuity_token"), route="path2_8_http"
    )
    proof_read = False
    if not token_agent_uuid:
        if _requires_http_read_proof(tool_name, arguments):
            # The REST form of the MCP middleware's rule (#945 section 1): a
            # pre_onboard read short-circuits only when the caller transmitted
            # proof of its own process session in this request. That is a
            # client_session_id the caller sent in the body, or an
            # X-Session-ID header (a verified continuity_token is handled
            # above). A server-inferred derivation (fingerprint, pin) stays
            # unbound: a read never mints, and never shows a co-located
            # sibling's state.
            #
            # A header is judged by the predicate the /mcp/ short-circuit
            # uses (identity/session.transport_session_is_read_proof). It
            # reaches the derivation in one of two ways, and the gate judges
            # the source that actually produced the key:
            #   - As a client_session_id that
            #     http_routes/tools._inject_http_client_session derived from
            #     it when the body had no client_session_id key. The
            #     derivation then reports explicit_client_session_id, and the
            #     injection recorded which header produced the id.
            #   - Directly, when the body carried a client_session_id that is
            #     null, empty or invalid: the injection leaves such a body
            #     alone, and the derivation skips it and falls through to the
            #     header.
            # This gate once took any caller_asserted derivation, which on
            # REST admitted an X-Client-Id / X-MCP-Client-Id header that
            # /mcp/ does not count: it names a client, not a process, so two
            # processes of one client could read each other's state. REST
            # session signals (_build_http_session_signals) carry no OAuth
            # client id and no Mcp-Session-Id.
            from src.mcp_handlers.context import get_session_proof_origin
            from src.mcp_handlers.identity.session import (
                transport_session_is_read_proof,
            )

            if get_session_proof_origin() != "caller_asserted":
                return None
            if derived_source is None or derived_source in (
                "explicit_client_session_id",
                "explicit_client_session_id_scoped",
            ):
                # The key is the client_session_id in the arguments (or the
                # derivation reported no source): judge the header the
                # transport derived the id from, or nothing when the caller
                # sent it.
                header_source = get_csid_injected_source()
            else:
                # The derivation fell through to a transport signal.
                header_source = derived_source
            if header_source is not None and not transport_session_is_read_proof(
                header_source
            ):
                return None
            proof_read = True

    _suppress_resolver_refresh = (
        _centralized_policy is not None
        and is_unproven_for_centralized_gate()
    )
    if _suppress_resolver_refresh:
        resolved = await resolve_session_identity(
            session_key,
            persist=False,
            model_type=arguments.get("model_type"),
            client_hint=arguments.get("client_hint"),
            resume=True,
            token_agent_uuid=token_agent_uuid,
            refresh_activity=False,
        )
    else:
        resolved = await resolve_session_identity(
            session_key,
            persist=False,
            model_type=arguments.get("model_type"),
            client_hint=arguments.get("client_hint"),
            resume=True,
            token_agent_uuid=token_agent_uuid,
        )
    # A resolver refusal can still carry the UUID it refused (for example,
    # ``_substrate_http_reject``).  That UUID is diagnostic context, not a
    # usable binding.  Treat every refusal/error shape as terminal here just
    # as the MCP identity middleware and explicit-bind corroboration do;
    # otherwise REST would stamp the rejected identity into the resolver-owned
    # context slot and let a dialectic write proceed as that caller.
    if (
        not resolved
        or resolved.get("created")
        or resolved.get("resume_failed")
        or resolved.get("error")
    ):
        _record_unbound_resolution(
            resolved,
            arguments,
            token_agent_uuid,
            caller_sent_session_id=caller_sent_session_id,
        )
        return None
    agent_uuid = resolved.get("agent_uuid")
    if not agent_uuid:
        _record_unbound_resolution(
            resolved,
            arguments,
            token_agent_uuid,
            caller_sent_session_id=caller_sent_session_id,
        )
        return None

    # Proof for a different UUID can identify the caller on a
    # cross-agent read, but cannot corroborate an explicit diagnostic claim.
    claimed = arguments.get("agent_id")
    if (
        _looks_like_uuid(claimed) and claimed != agent_uuid
        and tool_name != "use_tool"  # Nested targets run their own prebind.
        and _is_http_diagnostic_call(tool_name, arguments)
    ):
        return None
    update_context_agent_id(agent_uuid)
    if proof_read:
        # A proof-bearing pre_onboard read learns WHO is calling (the context
        # binding). It stamps no agent_id target, because on a browsable read
        # (a knowledge search) that argument becomes an author filter and hides
        # every other agent's findings; and it writes no sticky-cache entry and
        # skips this layer's session touch. The resolver's own TTL refresh on a
        # session hit still happens, exactly as for a proof-bearing MCP read:
        # the caller has just proven its session is live. Self-state reads take
        # the caller from context.
        return agent_uuid
    # Third and last prebind path, same rule (see _preserve_explicit_target):
    # a resumed session binding identifies the caller, not the target.
    _preserve_explicit_target(arguments, agent_uuid)
    # Admission-gated renewal: for strict centralized-gate calls, if PATH 1/2
    # or PATH 2.8 upgraded the binding to caller-proven, apply deferred
    # resolver session renewal and proceed; otherwise renew pin TTL, resolver
    # activity, sticky cache, and PG session activity ONLY when the single
    # request-scoped exemption decision admits the call. handler_owned calls
    # retain normal renewal unchanged.
    _skip_inferred_renewal = False
    if _centralized_policy is not None:
        if not is_unproven_for_centralized_gate(agent_uuid):
            if _suppress_resolver_refresh:
                from src.mcp_handlers.identity.resolution import (
                    refresh_resolved_session_activity,
                )

                await refresh_resolved_session_activity(
                    session_key,
                    agent_uuid=agent_uuid,
                    display_agent_id=resolved.get("agent_id"),
                    from_postgres=(resolved.get("source") == "postgres"),
                    trajectory_required=bool(
                        resolved.get("trajectory_checked", False)
                    ),
                )
        elif _centralized_policy == "reject_no_exempt":
            _skip_inferred_renewal = True
        else:
            _exempt_admitted = await resolve_caller_proof_exemption(agent_uuid)
            if _exempt_admitted:
                from src.mcp_handlers.context import get_deferred_pin_refresh_candidate
                from src.mcp_handlers.identity.resolution import (
                    refresh_resolved_session_activity,
                )
                from src.mcp_handlers.identity.session import refresh_onboard_pin_ttl

                _deferred_pin = get_deferred_pin_refresh_candidate()
                if _deferred_pin:
                    await refresh_onboard_pin_ttl(_deferred_pin)
                if _suppress_resolver_refresh:
                    await refresh_resolved_session_activity(
                        session_key,
                        agent_uuid=agent_uuid,
                        display_agent_id=resolved.get("agent_id"),
                        from_postgres=(resolved.get("source") == "postgres"),
                        trajectory_required=bool(
                            resolved.get("trajectory_checked", False)
                        ),
                    )
            else:
                _skip_inferred_renewal = True

    if not _skip_inferred_renewal:
        _cache_http_resolution(consult, resolved, agent_uuid, session_key)
        await _touch_http_session_activity(session_key, agent_uuid)
    return agent_uuid


# How many ``kwargs`` wrappers dispatch actually unwraps on this path.
_DISPATCH_UNWRAP_DEPTH = 2


def _http_dispatch_views(arguments: dict):
    """Argument views reachable by the REST runner and fallback middleware."""
    from src.mcp_handlers.middleware.params_step import unwrapped_views

    return unwrapped_views(arguments, _DISPATCH_UNWRAP_DEPTH) if "kwargs" in arguments else (arguments,)


_DIAGNOSTIC_CALLS = call_set(
    "rest.diagnostic_credentials",
    tools={"health_check", "detect_stuck_agents", "use_tool"},
    actions={("admin", "server_info"), ("admin", "connections")},
)


def _is_http_diagnostic_call(tool_name: str, arguments: dict) -> bool:
    return any(_DIAGNOSTIC_CALLS.matches(tool_name, view) for view in _http_dispatch_views(arguments))


def _requires_http_read_proof(tool_name: str, arguments: dict) -> bool:
    """Protect every reachable read from sticky and inferred bindings."""
    from src.mcp_handlers.decorators import get_call_identity_requirement

    return any(
        get_call_identity_requirement(tool_name, view) == "pre_onboard"
        for view in _http_dispatch_views(arguments)
    )


async def _resolve_http_bound_agent(
    tool_name: str,
    arguments: dict,
    signals,
) -> str | None:
    """Resolve an existing identity before dispatching a direct HTTP tool."""
    from src.mcp_handlers.context import set_unbound_resolution

    # Each prebind, nested ones included, starts with no resolver result.
    set_unbound_resolution(None)
    if not isinstance(arguments, dict) or _skips_http_prebind(tool_name):
        return None

    # Every path below stamps the resolved caller into an omitted agent_id.
    # For a call that must name its own target (agent archive and delete,
    # the same set /mcp/'s inject_identity leaves alone), that would turn
    # "no target" into "the caller". Whether the caller named one is read
    # here, before any path writes it, and the stamp is taken off again once
    # the caller is bound; a missing key and an empty one both mean no
    # target to the handler, which then refuses. The call is read as
    # dispatch will see it after unwrapping a ``kwargs`` wrapper: the stamp
    # lands on the outer dict, and an action or target inside ``kwargs``
    # only surfaces later, merged over it. Dispatch unwraps exactly twice
    # (the pipeline boundary, then the HTTP fallback), so the call is read at
    # each depth it can reach, 0 through 2, and any of them that is an unnamed
    # destructive call wins: a deeper ``get`` cannot cancel an outer
    # ``delete``. A wrapper below that depth is never unwrapped, so it must
    # not retarget a valid outer call either.
    from src.mcp_handlers.middleware.params_step import (
        EXPLICIT_TARGET_CALLS,
        SELF_RESOLVING_IDENTITY_CALLS,
        unwrapped_view,
    )

    unnamed_destructive = any(
        EXPLICIT_TARGET_CALLS.matches(tool_name, call) and not call.get("agent_id")
        for call in (
            unwrapped_view(arguments, depth)
            for depth in range(_DISPATCH_UNWRAP_DEPTH + 1)
        )
    )
    unnamed_self_resolving = any(
        SELF_RESOLVING_IDENTITY_CALLS.matches(tool_name, call) and not call.get("agent_id")
        for call in (
            unwrapped_view(arguments, depth)
            for depth in range(_DISPATCH_UNWRAP_DEPTH + 1)
        )
    )
    # Knowledge reads take the same treatment for a different reason: an
    # omitted agent_id must stay omitted, because the handler reads agent_id
    # as an AUTHOR FILTER. Stamped with the caller it answered every bound REST
    # search with the caller's own rows only, under a success envelope (0 of 20
    # operator decisions, 2026-10-20). /mcp/ never stamps these. Only the
    # knowledge subset of /mcp/'s browsable set is exempt here: dialectic
    # list/get read an omitted agent_id as "the caller's sessions" on REST, and
    # changing that is a separate decision. The view dispatch finally acts on
    # must be a knowledge read, and no depth may name another action, so a
    # write wrapped inside a read keeps its stamp.
    from src.mcp_handlers.middleware.params_step import is_knowledge_read

    views = [
        unwrapped_view(arguments, depth)
        for depth in range(_DISPATCH_UNWRAP_DEPTH + 1)
    ]
    unnamed_browsable = (
        is_knowledge_read(tool_name, views[-1])
        and not views[-1].get("agent_id")
        and all(
            is_knowledge_read(tool_name, view)
            for view in views
            if view.get("action") or view.get("op")
        )
    )
    if unnamed_destructive or unnamed_browsable or unnamed_self_resolving:
        try:
            return await _resolve_http_bound_caller(arguments, signals, tool_name)
        finally:
            arguments.pop("agent_id", None)
            from src.mcp_handlers.context import mark_agent_id_middleware_injected
            mark_agent_id_middleware_injected(False)
    return await _resolve_http_bound_caller(arguments, signals, tool_name)


async def _resolve_http_bound_caller(
    arguments: dict, signals, tool_name: str,
) -> str | None:
    from src.mcp_handlers.context import get_csid_injected_source
    from src.mcp_handlers.identity.session import transport_session_is_read_proof

    # Explicit corroboration runs before the read gate below. Apply the
    # same header rule to diagnostic reads without discarding token proof.
    source = get_csid_injected_source()
    claim = arguments
    if (
        source is not None
        and not transport_session_is_read_proof(source)
        and _is_http_diagnostic_call(tool_name, arguments)
    ):
        claim = arguments.copy()
        claim.pop("client_session_id", None)
    explicit_agent_id = await _bind_explicit_http_agent(claim)
    if explicit_agent_id:
        return explicit_agent_id

    operator_agent_id = await _resolve_http_operator(arguments, signals)
    if operator_agent_id:
        return operator_agent_id

    # A pre_onboard read is answered only on proof the caller sent in this
    # request (the gate in _resolve_http_session_binding, the REST form of
    # the /mcp/ #945 short-circuit). A sticky binding is the server's
    # inference: the transport key is the bare IP:UA fingerprint on REST. It
    # was consulted first and answered a read whose body carried a null or
    # empty client_session_id and no session header (the only REST read that
    # stays cacheable, because the transport injects an id into a body with
    # no client_session_id key) with the state of whichever agent last
    # resolved on that fingerprint. A read that carries proof is not
    # cacheable, so skipping the consult changes nothing for it, and the
    # session binding below writes no sticky entry for a pre_onboard read.
    # Writes are unchanged: their sticky binding is server_inferred, which
    # the strict write gate refuses unless the agent is substrate-earned.
    if _requires_http_read_proof(tool_name, arguments):
        consult = None
    else:
        cached_agent_id, consult = await _consult_http_sticky_binding(
            arguments, signals
        )
        if cached_agent_id:
            return cached_agent_id

    return await _resolve_http_session_binding(
        tool_name, arguments, signals, consult
    )


def _http_bool(value) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes")
