"""ASGI application assembly and runtime for the streamable MCP transport."""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import ipaddress
import os
import urllib.parse
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Optional, Sequence

from starlette.datastructures import Headers
from starlette.middleware.cors import CORSMiddleware
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route

from src.connection_tracker import ConnectionTrackingMiddleware
from src.log_redaction import install_uvicorn_redaction
from src.logging_utils import get_logger
from src.mcp_handlers.context import (
    SessionSignals,
    detect_client_from_user_agent,
    note_ua_fingerprint,
    reset_mcp_session_id,
    reset_session_context,
    reset_session_signals,
    reset_transport_client_hint,
    set_mcp_session_id,
    set_session_context,
    set_session_signals,
    set_transport_client_hint,
)
from src.mcp_listen_config import (
    check_mcp_bearer,
    check_oauth_bearer,
    cors_extra_origins,
    mcp_bearer_tokens,
)
from src.mcp_transport import Transport503EmissionMiddleware
from src.oauth_connectors import ConnectorRegistryUnavailableError
from src.trusted_networks import from_this_machine
from src.services.http_request_parser import (
    MAX_HTTP_SMALL_JSON_BODY,
    HttpToolRequestError,
    read_bounded_asgi_body,
)
from src.tool_mode_listing import (
    reset_request_advertisement_mode,
    set_request_advertisement_mode,
)

logger = get_logger(__name__)

AsgiCallable = Callable[
    [
        dict[str, Any],
        Callable[..., Awaitable[Any]],
        Callable[..., Awaitable[Any]],
    ],
    Awaitable[None],
]


@dataclass(frozen=True)
class McpAuthConfig:
    oauth_provider: Any = None
    auth_settings: Any = None
    required_scopes: Sequence[str] = ("mcp:tools",)
    #: True when the operator asked for an OAuth gate and building it failed.
    #: Distinguishes "no gate was configured" from "a configured gate is
    #: missing", which the provider being None cannot express on its own.
    gate_unavailable: bool = False
    #: True when a dedicated public listener carries the OAuth gate
    #: (UNITARES_OAUTH_PUBLIC_PORT). The gate then applies only to requests
    #: stamped ``scope["unitares_public_listener"]``, which only that
    #: listener's socket sets; nothing in a request can forge or strip it.
    oauth_public_listener_only: bool = False
    #: Client ID of the pre-registered OAuth client, if one is configured.
    static_client_id: str | None = None
    #: Server-held PKCE verifier for the static client (see
    #: ``StaticClientBasicAuthShim``); None disables the PKCE/scope compat.
    static_pkce_verifier: str | None = dataclasses.field(default=None, repr=False)


@dataclass(frozen=True)
class AuthDecision:
    allowed: bool
    oauth_client_id: str | None = None
    response: JSONResponse | None = None


@dataclass
class TransportContextTokens:
    session_context: Any = None
    mcp_session: Any = None
    client_hint: Any = None
    signals: Any = None
    advertisement_mode: Any = None


@dataclass
class McpTransportRuntime:
    app: Any
    session_manager: Any
    server: Any
    public_server: Any = None
    public_socket: Any = None

    async def serve(self) -> None:
        uds_socket_path, uds_task = await _start_uds_listener(self.app)
        public_task = None
        if self.public_server is not None:
            public_task = asyncio.create_task(
                _serve_public_listener(self.public_server, self.public_socket),
                name="unitares-public-oauth-listener",
            )
            if hasattr(self.server, "follower_task"):
                self.server.follower_task = public_task
        try:
            async with self.session_manager.run():
                logger.info("[STREAMABLE] Session manager started")
                await self.server.serve()
            logger.info("[STREAMABLE] Session manager shut down")
        finally:
            if public_task is not None:
                self.public_server.should_exit = True
                try:
                    await public_task
                except (asyncio.CancelledError, Exception):
                    pass
            await _stop_uds_listener(uds_socket_path, uds_task)


def _www_authenticate_header(auth_settings: Any) -> str:
    if not auth_settings or not auth_settings.resource_server_url:
        return "Bearer"
    try:
        from mcp.server.auth.routes import build_resource_metadata_url

        resource_metadata_url = build_resource_metadata_url(
            auth_settings.resource_server_url
        )
        return f'Bearer resource_metadata="{resource_metadata_url}"'
    except Exception:
        return "Bearer"


#: Scope key the public listener stamps on every request it accepts.
PUBLIC_LISTENER_SCOPE_KEY = "unitares_public_listener"

#: Peers whose X-Forwarded-For uvicorn applies: a reverse proxy on this host.
#: Every loopback address, in every form a peer can take (IPv4-mapped on a
#: dual-stack bind included), because the REST trusted-network check trusts
#: all of 127.0.0.0/8 and ::1 as loopback. A proxy uvicorn did not recognise
#: would pass its callers through that check with its own loopback address.
# Networks, not bare addresses: uvicorn matches a bare IPv6 address with its
# zone id, so ``::1`` would miss a ``::1%lo`` peer the bypass still trusts.
FORWARDED_ALLOW_IPS = "127.0.0.0/8,::1/128,::ffff:127.0.0.0/104"


def _main_forwarded_allow_ips() -> str:
    """Trust forwarded headers from loopback and one optional private proxy on the main listener."""
    raw = os.getenv("UNITARES_MCP_PROXY_IP", "")
    if not raw:
        return FORWARDED_ALLOW_IPS
    # Never pass raw configuration through to Uvicorn, which also accepts
    # wildcards, networks, and comma-separated lists of trusted peers.
    try:
        peer = ipaddress.IPv4Address(raw)
    except ipaddress.AddressValueError:
        raise ValueError("UNITARES_MCP_PROXY_IP requires one RFC 1918 IPv4 address") from None
    if not any(peer in ipaddress.IPv4Network(net) for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
        raise ValueError("UNITARES_MCP_PROXY_IP requires one RFC 1918 IPv4 address")
    # A dual-stack socket can report this same IPv4 peer as an IPv6 address.
    return f"{FORWARDED_ALLOW_IPS},{peer},::ffff:{peer}/128"


class LowercaseWebSocketHeaders:
    """Lowercase WebSocket header names before anything reads them.

    ASGI requires lowercased header names, and Starlette's ``Headers``
    relies on it. uvicorn's websockets-sansio protocol, which serves
    ``/ws/eisv``, passes the client's casing through (``Origin``,
    ``Authorization``, ``Cookie``), so every lookup on a WebSocket scope
    missed a title-cased header: a bearer token, the passkey Origin pin and
    the session cookie were all invisible, and legitimate clients were
    refused. HTTP scopes already arrive lowercased and pass through as is.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "websocket" and scope.get("headers"):
            scope = {**scope, "headers": [(k.lower(), v) for k, v in scope["headers"]]}
        await self.app(scope, receive, send)


class BoundedRegistrationBody:
    """Refuse an OAuth client-registration body past its cap with 413.

    The SDK's registration handler buffers the whole body before it parses
    it, and the route needs no credential when dynamic registration is on.
    Client metadata is a few KB, so the cap matches the token-body cap.
    """

    def __init__(self, app: Any, *, path: str = "/register", max_bytes: int = MAX_HTTP_SMALL_JSON_BODY):
        self.app = app
        self._path = path
        self._max_bytes = max_bytes

    async def __call__(self, scope, receive, send) -> None:
        if (
            scope.get("type") == "http"
            and scope.get("method") == "POST"
            and scope.get("path") == self._path
        ):
            try:
                receive = await read_bounded_asgi_body(scope, receive, self._max_bytes)
            except HttpToolRequestError as exc:
                await JSONResponse(exc.payload, status_code=exc.status_code)(
                    scope, receive, send
                )
                return
        await self.app(scope, receive, send)


def mark_public_listener(app: Any) -> AsgiCallable:
    """Wrap ``app`` so every request through it is stamped as public.

    The stamp is set by the listening socket's server, never by the request,
    which is what makes it safe to gate on where Host, peer address and
    forwarding headers are not.
    """

    async def public_app(scope, receive, send):
        await app({**scope, PUBLIC_LISTENER_SCOPE_KEY: True}, receive, send)

    return public_app


async def authorize_mcp_request(
    scope: dict[str, Any],
    auth_config: McpAuthConfig,
) -> AuthDecision:
    """Evaluate the static/OAuth bearer gate against one allowlist snapshot.

    With ``oauth_public_listener_only``, everything below applies only to the
    public listener; requests on the main listener are served as if no OAuth
    gate were configured, including when the gate failed to build.

    Fails closed at the ROUTE when a configured gate could not be built. An
    operator who set ``UNITARES_OAUTH_ISSUER_URL`` asked for a gate; if
    construction raised at startup, serving ``/mcp`` unauthenticated answers a
    different question than the one they asked, and on a public deployment it
    exposes the whole tool catalog and the knowledge graph. Refusing the route
    is the honest answer to "the gate you configured is missing."

    Deliberately narrower than refusing to start. This process also serves
    ``/health*``, ``/v1``, the EISV websocket, the dashboard and the UDS
    resident listener, each with its own independent gate and none of them
    dependent on OAuth. Killing all of them for a fault in one turns a route
    misconfiguration into a fleet outage, and ``src/mcp_compat.py`` records
    what that costs: launchd respawns forever while a sibling port keeps
    reporting healthy.

    503 rather than 401 because the state is the server's, not the caller's,
    and because it is then observable over the wire — a diagnostic can read it
    instead of inferring the gate from an environment variable, which is how
    a check came to report an ungated route as healthy.

    A bearer allowlist overrides it. The requirement is a gate, not OAuth, so
    an operator whose OAuth broke can still reach the route with the second
    credential rather than being locked out by their own hardening.
    """
    bearer_allow = mcp_bearer_tokens()
    if (
        not bearer_allow
        and auth_config.oauth_public_listener_only
        and not scope.get(PUBLIC_LISTENER_SCOPE_KEY)
    ):
        # The main listener is not gated by OAuth. A token a local client does
        # present still attributes the session to its OAuth client.
        if auth_config.oauth_provider is not None:
            ok, client_id = await check_oauth_bearer(
                Headers(scope=scope).get("authorization"),
                auth_config.oauth_provider,
            )
            if ok and client_id:
                return AuthDecision(allowed=True, oauth_client_id=f"oauth:{client_id}")
        return AuthDecision(allowed=True)
    if not bearer_allow and auth_config.gate_unavailable:
        return AuthDecision(
            allowed=False,
            response=JSONResponse(
                {
                    "error": "auth_unavailable",
                    "detail": (
                        "an OAuth gate is configured for /mcp but could not be "
                        "built at startup, so the route is closed rather than "
                        "served unauthenticated; set UNITARES_MCP_BEARER_TOKENS "
                        "for a credential that does not depend on OAuth, or fix "
                        "the OAuth configuration and restart"
                    ),
                },
                status_code=503,
            ),
        )
    if not bearer_allow and auth_config.oauth_provider is None:
        return AuthDecision(allowed=True)

    authorization = Headers(scope=scope).get("authorization")
    static_bearer_ok = bool(bearer_allow) and check_mcp_bearer(
        authorization,
        bearer_allow,
    )
    oauth_bearer_ok = False
    oauth_client_id = None
    oauth_transient_error = False
    if auth_config.oauth_provider is not None:
        required_scopes = (
            auth_config.auth_settings.required_scopes
            if auth_config.auth_settings
            else auth_config.required_scopes
        )
        try:
            oauth_bearer_ok, client_id = await check_oauth_bearer(
                authorization,
                auth_config.oauth_provider,
                required_scopes=required_scopes,
                raise_on_error=True,
            )
        except ConnectorRegistryUnavailableError:
            oauth_transient_error = True
            client_id = None
        if client_id:
            oauth_client_id = f"oauth:{client_id}"

    if static_bearer_ok or oauth_bearer_ok:
        return AuthDecision(allowed=True, oauth_client_id=oauth_client_id)

    if oauth_transient_error:
        return AuthDecision(
            allowed=False,
            response=JSONResponse(
                {
                    "error": "temporarily_unavailable",
                    "detail": (
                        "OAuth connector registry is temporarily unavailable; "
                        "retry shortly"
                    ),
                },
                status_code=503,
                headers={"Retry-After": "5"},
            ),
        )

    detail = (
        "valid bearer token or OAuth access token required for /mcp"
        if auth_config.oauth_provider is not None
        else "valid bearer token required for /mcp"
    )
    return AuthDecision(
        allowed=False,
        response=JSONResponse(
            {"error": "unauthorized", "detail": detail},
            status_code=401,
            headers={
                "WWW-Authenticate": _www_authenticate_header(
                    auth_config.auth_settings
                )
            },
        ),
    )


_MCP_PATH_MODES: dict[str, Optional[str]] = {
    "": None,
    "/": None,
    "/mcp": None,
    "/mcp/": None,
    "/full": "full",
    "/full/": "full",
    "/mcp/full": "full",
    "/mcp/full/": "full",
    "/progressive": "progressive",
    "/progressive/": "progressive",
    "/mcp/progressive": "progressive",
    "/mcp/progressive/": "progressive",
}
_VALID_REQUEST_MODES = frozenset({"progressive", "full"})


def resolve_mcp_request_mode(
    scope: dict[str, Any],
) -> tuple[Optional[str], Optional[tuple[int, dict[str, Any]]]]:
    """Resolve per-request MCP advertisement mode from path and query string."""
    raw_path = scope.get("path", "") or ""
    root_path = (scope.get("root_path", "") or "").rstrip("/")
    if root_path and (raw_path == root_path or raw_path.startswith(root_path + "/")):
        raw_path = raw_path[len(root_path) :]
    if raw_path not in _MCP_PATH_MODES:
        return None, (404, {"error": "Not found"})
    path_mode = _MCP_PATH_MODES[raw_path]

    raw_qs = scope.get("query_string", b"")
    if isinstance(raw_qs, bytes):
        qs = raw_qs.decode("latin-1")
    else:
        qs = str(raw_qs or "")

    query_mode: Optional[str] = None
    if qs:
        parsed = urllib.parse.parse_qs(qs, keep_blank_values=True)
        if "mode" in parsed:
            values = [v.strip().lower() for v in parsed["mode"]]
            if (
                not values
                or any(v not in _VALID_REQUEST_MODES for v in values)
                or len(set(values)) > 1
            ):
                return None, (
                    400,
                    {
                        "error": (
                            "Invalid mode parameter; expected 'progressive' or 'full'"
                        )
                    },
                )
            query_mode = values[0]

    if path_mode is not None and query_mode is not None and path_mode != query_mode:
        return None, (
            400,
            {"error": "Conflicting advertisement mode in path and query"},
        )

    return path_mode or query_mode, None


def capture_transport_context(
    scope: dict[str, Any],
    *,
    oauth_client_id: str | None,
    advertisement_mode: str | None = None,
) -> TransportContextTokens:
    """Capture request headers into transport contextvars without resolving identity."""
    tokens = TransportContextTokens()
    try:
        tokens.advertisement_mode = set_request_advertisement_mode(advertisement_mode)
        headers = Headers(scope=scope)
        mcp_session_id = headers.get("mcp-session-id")
        client = scope.get("client")
        client_ip = client[0] if client and len(client) >= 1 else "unknown"
        user_agent = headers.get("user-agent", "unknown")
        ua_fingerprint = hashlib.md5(user_agent.encode()).hexdigest()[:6]
        note_ua_fingerprint(ua_fingerprint, user_agent)

        x_session_id = headers.get("x-session-id")
        x_client_id = headers.get("x-client-id") or headers.get("x-mcp-client-id")
        detected_client = detect_client_from_user_agent(user_agent)
        from src.model_harness_provenance import runtime_signal_fields_from_headers

        runtime_fields = runtime_signal_fields_from_headers(headers)
        ip_ua_fingerprint = f"{client_ip}:{ua_fingerprint}"
        peer_pid = scope.get("unitares_peer_pid")

        signals = SessionSignals(
            mcp_session_id=mcp_session_id,
            x_session_id=x_session_id,
            x_client_id=x_client_id,
            oauth_client_id=oauth_client_id,
            ip_ua_fingerprint=ip_ua_fingerprint,
            user_agent=user_agent,
            client_hint=detected_client,
            **runtime_fields,
            x_agent_name=headers.get("x-agent-name"),
            x_agent_id=headers.get("x-agent-id"),
            transport="uds" if peer_pid is not None else "mcp",
            peer_pid=peer_pid,
            unitares_operator_token=headers.get("x-unitares-operator"),
            # An OAuth caller is a remote connector whatever address it uses.
            same_machine=oauth_client_id is None and from_this_machine(scope),
        )
        tokens.signals = set_session_signals(signals)
        if mcp_session_id:
            tokens.mcp_session = set_mcp_session_id(mcp_session_id)

        client_id = x_session_id or oauth_client_id or x_client_id or ip_ua_fingerprint
        scope.setdefault("state", {})["governance_client_id"] = client_id
        tokens.session_context = set_session_context(
            session_key=signals.ip_ua_fingerprint or "unknown",
            client_session_id=x_session_id or x_client_id,
            user_agent=user_agent,
        )
        if detected_client:
            tokens.client_hint = set_transport_client_hint(detected_client)
        return tokens
    except Exception:
        reset_transport_context(tokens)
        raise


def reset_transport_context(tokens: TransportContextTokens) -> None:
    """Best-effort reset of every contextvar set at request entry."""
    resets = (
        (tokens.advertisement_mode, reset_request_advertisement_mode),
        (tokens.session_context, reset_session_context),
        (tokens.mcp_session, reset_mcp_session_id),
        (tokens.client_hint, reset_transport_client_hint),
        (tokens.signals, reset_session_signals),
    )
    for token, reset in resets:
        if token is None:
            continue
        try:
            reset(token)
        except Exception:
            pass


def make_streamable_mcp_asgi(
    session_manager: Any,
    *,
    auth_config: McpAuthConfig,
) -> AsgiCallable:
    """Build the authenticated ASGI adapter around the SDK session manager."""
    return _StreamableMcp(session_manager, auth_config)


@dataclass
class _StreamableMcp:
    # Starlette Route treats a function as a Request -> Response endpoint,
    # and a callable instance as an ASGI app. Both paths use this same app.
    session_manager: Any
    auth_config: McpAuthConfig

    async def __call__(self, scope, receive, send) -> None:
        if scope.get("type") != "http":
            return

        decision = await authorize_mcp_request(scope, self.auth_config)
        if not decision.allowed:
            assert decision.response is not None
            await decision.response(scope, receive, send)
            return

        req_mode, mode_error = resolve_mcp_request_mode(scope)
        if mode_error is not None:
            status_code, payload = mode_error
            await JSONResponse(payload, status_code=status_code)(scope, receive, send)
            return

        if scope.get("method") == "POST":
            # The SDK buffers the whole POST body before its own checks; count
            # it against the REST tool cap first.
            try:
                receive = await read_bounded_asgi_body(scope, receive)
            except HttpToolRequestError as exc:
                await JSONResponse(exc.payload, status_code=exc.status_code)(
                    scope, receive, send
                )
                return

        tokens = TransportContextTokens()
        try:
            tokens = capture_transport_context(
                scope,
                oauth_client_id=decision.oauth_client_id,
                advertisement_mode=req_mode,
            )
        except Exception as exc:
            logger.debug("[/mcp] Could not capture context: %s", exc)
            tokens.advertisement_mode = set_request_advertisement_mode(req_mode)

        try:
            await self.session_manager.handle_request(scope, receive, send)
        except Exception as exc:
            logger.error("Streamable HTTP error: %s", exc, exc_info=True)
            await JSONResponse(
                {
                    "error": "Streamable HTTP transport error",
                    "details": str(exc),
                },
                status_code=500,
            )(scope, receive, send)
        finally:
            reset_transport_context(tokens)


def _log_transport_security(session_manager: Any, *, host: str) -> None:
    security = session_manager.security_settings
    if security is not None and security.enable_dns_rebinding_protection:
        logger.info(
            "/mcp Host/Origin validation ENFORCED — allowed_hosts=%s "
            "allowed_origins=%s (add more via UNITARES_MCP_ALLOWED_HOSTS / _ORIGINS)",
            security.allowed_hosts,
            security.allowed_origins,
        )
        return
    logger.warning(
        "/mcp Host/Origin validation DISABLED via "
        "UNITARES_MCP_DNS_REBIND_PROTECTION — any Host/Origin is accepted%s",
        "; server is bound to all interfaces" if host == "0.0.0.0" else "",
    )


def _create_base_application(mcp: Any) -> Any:
    """Create the body-reading-capable SDK app without its unused SSE bypass.

    The bare Starlette app historically broke REST POST body reads. The SDK's
    SSE app supplies the required plumbing, but its /sse and /messages routes
    reach the same tools without the /mcp bearer gate, so they must be pruned.
    """
    app = mcp.sse_app()
    sse_path = getattr(mcp.settings, "sse_path", "/sse")
    message_path = getattr(mcp.settings, "message_path", "/messages/").rstrip("/")
    pruned = [
        route
        for route in app.routes
        if getattr(route, "path", None) in (sse_path, message_path)
    ]
    app.routes[:] = [
        route
        for route in app.routes
        if getattr(route, "path", None) not in (sse_path, message_path)
    ]
    logger.info(
        "Pruned %d unused/ungated SSE route(s): %s, %s",
        len(pruned),
        sse_path,
        message_path,
    )
    return app


def _configure_middleware(
    app: Any,
    *,
    server_ready_fn: Callable[[], bool],
    server_version: str,
) -> None:
    cors_origins = [
        "http://localhost:8767",
        "http://127.0.0.1:8767",
    ]
    cors_allow_origin = os.getenv("UNITARES_HTTP_CORS_ALLOW_ORIGIN")
    if cors_allow_origin:
        cors_origins.append(cors_allow_origin)
    cors_origins.extend(cors_extra_origins())
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["*"],
        expose_headers=["*"],
        # Passkey sessions stay same-origin; credentialed CORS would make the
        # cookie ambient cross-origin state and weaken the explicit CSRF header.
        allow_credentials=False,
    )
    app.add_middleware(
        ConnectionTrackingMiddleware,
        server_ready_fn=server_ready_fn,
        server_version=server_version,
    )
    # This is the single Wave 3 503 measurement point. Cutover proxies must not
    # emit a second numerator row for the same response.
    app.add_middleware(Transport503EmissionMiddleware)


def _register_application_routes(
    app: Any,
    *,
    mcp: Any,
    session_manager: Any,
    auth_config: McpAuthConfig,
    server_ready_fn: Callable[[], bool],
    server_start_time: float,
    server_version: str,
    server_build_sha: str,
) -> None:
    from src.http_api import register_http_routes
    from src.mcp_handlers.wave3a_admin import register_wave3a_admin_routes
    from src.mcp_handlers.wave3a_probe import register_wave3a_probe_routes
    from src.wave3a_routing import apply_env_flag_routes

    register_http_routes(
        app,
        server_ready_fn=server_ready_fn,
        server_start_time=server_start_time,
        server_version=server_version,
        has_streamable_http=True,
        mcp_server_name=mcp.name,
        server_build_sha=server_build_sha,
        mount_route_packs=False,
        oauth_provider=auth_config.oauth_provider,
        oauth_settings=auth_config.auth_settings,
        oauth_setup_failed=auth_config.gate_unavailable,
    )
    register_wave3a_probe_routes(app)
    register_wave3a_admin_routes(app)

    # The Wave3a routing table starts empty each boot; explicit environment
    # flags opt handlers into the BEAM path.
    wave3a_added = apply_env_flag_routes()
    if wave3a_added:
        logger.info(
            "[wave3a-routing] startup-hook added %d route(s): %s",
            len(wave3a_added),
            wave3a_added,
        )

    # Mount alone redirects the advertised /mcp to /mcp/ before the gate
    # can challenge the client. Keep the mount for /mcp/ and its mode paths.
    streamable = make_streamable_mcp_asgi(session_manager, auth_config=auth_config)
    app.routes.extend([Route("/mcp", streamable), Mount("/mcp", app=streamable)])
    logger.info("Registered /mcp endpoint for Streamable HTTP transport")

    # Extensions mount after every core route, so the collision check sees them all.
    from src.http_routes.packs import register_route_packs

    register_route_packs(app, logger=logger)


def build_transport_runtime(
    mcp: Any,
    *,
    auth_config: McpAuthConfig,
    host: str,
    port: int,
    reload: bool,
    server_ready_fn: Callable[[], bool],
    set_server_ready: Callable[[], None],
    server_start_time: float,
    server_version: str,
    server_build_sha: str,
    public_socket: Any = None,
) -> McpTransportRuntime:
    """Assemble the ASGI app, streamable manager, and uvicorn server."""
    import uvicorn

    from src.background_tasks import start_all_background_tasks
    from src.mcp_compat import lowlevel_server
    from src.mcp_listen_config import build_streamable_session_manager

    # Attach DNS-rebinding settings to the manager that actually serves /mcp;
    # high-level FastMCP settings do not reach this manually mounted transport.
    session_manager = build_streamable_session_manager(lowlevel_server(mcp))
    logger.info("Streamable HTTP transport available at /mcp")
    _log_transport_security(session_manager, host=host)

    app = _create_base_application(mcp)
    _configure_middleware(
        app,
        server_ready_fn=server_ready_fn,
        server_version=server_version,
    )
    if auth_config.oauth_public_listener_only and public_socket is None:
        # No public listener means nothing carries the confined gate, so fall
        # back to gating every request rather than none of them.
        logger.error(
            "No public OAuth listener is serving; %s",
            "OAuth is unavailable, so every /mcp request on the main listener "
            "answers 503"
            if auth_config.gate_unavailable
            else "OAuth now gates every /mcp request on the main listener",
        )
        auth_config = dataclasses.replace(auth_config, oauth_public_listener_only=False)
    # The same middleware checks raw resource indicators for static and
    # dynamically registered clients, even without a managed registry.
    if (getattr(auth_config.oauth_provider, "connector_registry", None) is not None
            or getattr(auth_config.oauth_provider, "resource_url", None) is not None):
        from src.oauth_connector_transport import install_connector_transport

        install_connector_transport(app, auth_config.oauth_provider)
    if auth_config.oauth_provider is not None and auth_config.static_client_id:
        from src.oauth_provider import StaticClientBasicAuthShim

        app.add_middleware(
            StaticClientBasicAuthShim,
            client_id=auth_config.static_client_id,
            pkce_verifier=auth_config.static_pkce_verifier,
        )
    if auth_config.oauth_provider is not None:
        from src.oauth_provider import OAuthAttemptLogger

        # Added after the shim, so outside it: it logs what the client
        # actually sent, not the compat rewrite.
        app.add_middleware(OAuthAttemptLogger, static_client_id=auth_config.static_client_id)
        app.add_middleware(BoundedRegistrationBody)
    start_all_background_tasks(set_ready=set_server_ready)
    _register_application_routes(
        app,
        mcp=mcp,
        session_manager=session_manager,
        auth_config=auth_config,
        server_ready_fn=server_ready_fn,
        server_start_time=server_start_time,
        server_version=server_version,
        server_build_sha=server_build_sha,
    )

    # Added last, so outermost: every middleware and route below sees the
    # spec-conformant lowercase names.
    app.add_middleware(LowercaseWebSocketHeaders)
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_level="info",
        reload=reload,
        limit_concurrency=100,
        timeout_keep_alive=5,
        timeout_graceful_shutdown=10,
        forwarded_allow_ips=_main_forwarded_allow_ips(),
        proxy_headers=True,
        ws="websockets-sansio",
    )
    main_server = (
        _leader_server_class()(config) if public_socket is not None else uvicorn.Server(config)
    )
    public_server = None
    if public_socket is not None:
        # The tunnel connector runs on loopback. Only the main listener
        # also accepts forwarded headers from the configured bridge proxy.
        public_server = _follower_server_class()(
            main_server,
            uvicorn.Config(
                mark_public_listener(app),
                # Informational: serve() is handed the pre-bound socket.
                host="127.0.0.1",
                port=public_socket.getsockname()[1],
                log_level="info",
                lifespan="off",
                limit_concurrency=100,
                timeout_keep_alive=5,
                timeout_graceful_shutdown=10,
                forwarded_allow_ips=FORWARDED_ALLOW_IPS,
                proxy_headers=True,
                ws="websockets-sansio",
            ),
        )
        logger.info(
            "Public OAuth listener on 127.0.0.1:%d; /mcp OAuth applies there only",
            public_socket.getsockname()[1],
        )
    # After both Config objects: each Config.__init__ calls configure_logging()
    # (uvicorn's dictConfig).  Installing the filter after both means it
    # survives regardless of which Config ran last.
    install_uvicorn_redaction()
    return McpTransportRuntime(
        app=app,
        session_manager=session_manager,
        server=main_server,
        public_server=public_server,
        public_socket=public_socket,
    )


def bind_public_socket(public_port: int, *, main_port: int) -> Any:
    """Bind the public listener's loopback socket, or return None.

    Bound by the caller rather than by uvicorn: uvicorn's startup calls
    ``sys.exit`` on a bind error, which escapes an asyncio task and would take
    the main listener down with it. ``main()`` binds it after bootstrap (so a
    predecessor has released the port) and before building the runtime. When
    this returns None, ``build_transport_runtime`` gates every request on the
    main listener instead, so a bad port fails closed.
    """
    import socket

    if public_port == main_port:
        logger.error(
            "Public OAuth listener NOT started: UNITARES_OAUTH_PUBLIC_PORT equals "
            "the main port %d",
            main_port,
        )
        return None
    # SO_REUSEADDR (kept so a restart is not refused by TIME_WAIT) lets BSD and
    # macOS bind 127.0.0.1:P over another process's 0.0.0.0:P listener, which
    # would silently steal that service's loopback traffic. Anything that
    # already answers on the port is therefore treated as "in use".
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.settimeout(0.5)
    try:
        in_use = probe.connect_ex(("127.0.0.1", public_port)) == 0
    except OSError:
        in_use = False
    finally:
        probe.close()
    if in_use:
        # The port is not named: CodeQL treats values read from an *AUTH*
        # variable as secrets; the operator knows what they set.
        logger.error(
            "Public OAuth listener NOT started: something already listens on "
            "the UNITARES_OAUTH_PUBLIC_PORT port"
        )
        return None
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", public_port))
        sock.listen(2048)
        sock.setblocking(False)
    except OSError as exc:
        sock.close()
        logger.error(
            "Public OAuth listener NOT started on the UNITARES_OAUTH_PUBLIC_PORT "
            "port (%s)",
            type(exc).__name__,
        )
        return None
    return sock


def _leader_server_class() -> type:
    """A uvicorn Server whose shutdown waits for the public listener's drain.

    On SIGTERM uvicorn restores the original handler and re-raises the signal
    as soon as the leader's own shutdown returns; with no handler installed
    the process ends there. The public listener drains concurrently (it
    follows ``should_exit``) but would be cut off whenever the main listener
    finished first, which is the usual case once the tunnel's traffic moves
    to the public port. Awaiting the follower inside ``shutdown`` keeps its
    drain within the captured-signal window.
    """
    import uvicorn

    class LeaderServer(uvicorn.Server):
        follower_task: Any = None

        async def shutdown(self, sockets: Any = None) -> None:
            await super().shutdown(sockets=sockets)
            task = self.follower_task
            if task is None or task.done():
                return
            grace = self.config.timeout_graceful_shutdown or 10
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=grace + 5)
            except (asyncio.TimeoutError, Exception):
                logger.warning("Public OAuth listener did not finish draining in time")

    return LeaderServer


def _follower_server_class() -> type:
    """A uvicorn Server that exits with a leader and never touches signals.

    uvicorn's ``serve()`` installs its own SIGINT/SIGTERM handlers and chains
    to whatever it replaced, so a second server started after the main one
    would own the signal and drain first while the main listener kept taking
    work. The follower leaves signals to the main server and stops when it
    does, so both drain together.
    """
    import contextlib

    import uvicorn

    class FollowerServer(uvicorn.Server):
        def __init__(self, leader: Any, config: Any) -> None:
            self._leader = leader
            self._own_exit = False
            self._own_force = False
            super().__init__(config)

        @property
        def should_exit(self) -> bool:  # type: ignore[override]
            return self._own_exit or bool(self._leader.should_exit)

        @should_exit.setter
        def should_exit(self, value: bool) -> None:
            self._own_exit = value

        # A second Ctrl-C / SIGTERM sets force_exit on the leader only; mirror
        # it so the follower abandons its drain too instead of running out
        # its full graceful timeout.
        @property
        def force_exit(self) -> bool:  # type: ignore[override]
            return self._own_force or bool(getattr(self._leader, "force_exit", False))

        @force_exit.setter
        def force_exit(self, value: bool) -> None:
            self._own_force = value

        @contextlib.contextmanager
        def capture_signals(self):  # type: ignore[override]
            yield

    return FollowerServer


async def _serve_public_listener(server: Any, sock: Any) -> None:
    try:
        await server.serve(sockets=[sock])
    except SystemExit:
        # Belt and braces for any other startup exit: never the main listener's.
        logger.error("Public OAuth listener exited during startup; main listener unaffected")
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # Nothing awaits this task until shutdown, so without this a crash
        # would leave the tunnel refused with no trace in the logs.
        logger.error(
            "Public OAuth listener STOPPED (%s); the public entry point is down "
            "until restart, the main listener is unaffected",
            type(exc).__name__,
        )


async def _start_uds_listener(app: Any) -> tuple[str | None, asyncio.Task[None] | None]:
    """Start the optional kernel-attested resident listener."""
    socket_path = os.getenv("UNITARES_UDS_SOCKET")
    if not socket_path:
        return None, None
    try:
        from src.uds_listener import start_uds_listener

        task = await start_uds_listener(app, socket_path)
        logger.info("[UDS] substrate-attestation listener started at %s", socket_path)
        return socket_path, task
    except Exception as exc:
        logger.error(
            "[UDS] failed to start listener at %s: %s; "
            "HTTP-only mode (substrate residents will fall back)",
            socket_path,
            exc,
            exc_info=True,
        )
        # Never claim a path this process did not bind: shutdown unlinks the
        # returned path, which could belong to another live server (#2662).
        return None, None


async def _stop_uds_listener(
    socket_path: str | None,
    task: asyncio.Task[None] | None,
) -> None:
    # Socket ownership is task-scoped: the task's ``finally`` closes its
    # socket, identity-checks/unlinks its node, and only then releases the
    # lifetime lock.  A second path-based cleanup here could race a listener
    # that starts after the old task exits and accidentally target its claim.
    _ = socket_path
    if task is not None:
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass
