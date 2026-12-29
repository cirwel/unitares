"""SDK integration for operator-managed confidential OAuth clients.

Keep SDK authorization-code/PKCE/token handling; replace only client secret
verification. Legacy env/DCR clients retain the SDK authenticator. Managed
clients never carry a plaintext secret (or a digest-as-password) in SDK objects.
"""
from __future__ import annotations

import asyncio
import hmac
from urllib.parse import parse_qsl

from mcp.server.auth.handlers.token import TokenHandler
from mcp.server.auth.middleware.client_auth import AuthenticationError, ClientAuthenticator
from starlette.exceptions import HTTPException
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route, request_response

from src.oauth_connectors import managed_client_id, secret_digest
from src.oauth_provider import (
    _REQUEST_CONNECTOR_CACHE, StaticClientBasicAuthShim, _basic_credentials,
    _is_urlencoded, _MAX_TOKEN_BODY, _peek_body, _replay,
)


class ConnectorAuthenticator(ClientAuthenticator):
    async def authenticate_request(self, request: Request):
        raw_urlencoded = await request.body() if _is_urlencoded(request.scope) else b""
        fields = await request.form()
        client_id = str(fields.get("client_id") or "")
        if not managed_client_id(client_id):
            return await super().authenticate_request(request)
        if not _is_urlencoded(request.scope) or b";" in raw_urlencoded:
            raise AuthenticationError("Managed connectors require form-encoded token requests")
        record = await self.provider.managed_connector(client_id)
        supplied = fields.get("client_secret")
        if (record is None or not isinstance(supplied, str)
                or not hmac.compare_digest(secret_digest(supplied), record["secret_hash"])):
            raise AuthenticationError("Invalid connector credentials or disabled connector")
        client = await self.provider.get_client(client_id)
        if client is None:
            raise AuthenticationError("Connector is disabled or unavailable")
        return client


class ConnectorCompatibility:
    """Bounded request handling, plus the existing confidential-client shim.

    The shim accepts Basic and form authentication and supports confidential
    clients that omit PKCE. It never replaces a supplied PKCE challenge or
    verifier. Authentication always still requires the real client secret.
    """
    def __init__(self, app, *, provider):
        self.app = app
        self.provider = provider

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        token = _REQUEST_CONNECTOR_CACHE.set((asyncio.current_task(), {}))
        try:
            return await self._handle_http(scope, receive, send)
        finally:
            _REQUEST_CONNECTOR_CACHE.reset(token)

    async def _handle_http(self, scope, receive, send):
        if scope.get("path") not in ("/token", "/authorize"):
            return await self.app(scope, receive, send)
        method = scope.get("method")
        body = b""
        text = ""
        if method == "GET":
            fields = Request(scope).query_params.multi_items()
        elif method == "POST":
            # All token requests are bounded, including unknown clients. Reject
            # ambiguous encodings instead of letting the authenticator and shim
            # interpret different credentials.
            seen, body, complete, replay = await _peek_body(receive, _MAX_TOKEN_BODY)
            if not complete:
                return await JSONResponse({"error": "invalid_request"}, 413)(scope, receive, send)
            receive = replay
            try:
                async with Request(scope, receive=_replay(seen)).form() as form:
                    fields = form.multi_items()
            except HTTPException:
                return await JSONResponse({"error": "invalid_request"}, 400)(scope, receive, send)
            text = body.decode("utf-8", errors="replace")
        else:
            return await self.app(scope, receive, send)
        # The SDK flattens repeated indicators and doesn't forward /token
        # resource to the grant handlers. Check every value before consuming
        # a grant, using the SDK's form parser for all client types.
        target = self.provider.resource_url
        if target is not None and any(k == "resource" and v != target for k, v in fields):
            response = JSONResponse(
                {"error": "invalid_target"}, 400, headers={"Cache-Control": "no-store"},
            )
            # Match the SDK routes. Only the token endpoint permits CORS.
            app = _token_cors(response) if scope["path"] == "/token" else response
            return await app(scope, receive, send)
        if method == "POST" and not _is_urlencoded(scope):
            # Legacy multipart requests remain the SDK's responsibility.
            return await self.app(scope, receive, send)
        values = dict(fields)
        basic = _basic_credentials(scope) if scope.get("path") == "/token" else None
        client_id = values.get("client_id") or (basic[0] if basic else "")
        if method == "POST" and b";" in body and (
            managed_client_id(client_id)
            or any(
                managed_client_id(value)
                for key, value in parse_qsl(text.replace(";", "&"), keep_blank_values=True)
                if key == "client_id"
            )
        ):
            return await JSONResponse({"error": "invalid_request"}, 400)(scope, receive, send)
        if not managed_client_id(client_id):
            return await self.app(scope, receive, send)
        # No duplicated fields or conflicting credential sources on /token for
        # managed clients; on /authorize, permit repeated parameters such as
        # RFC 8707 `resource` while still rejecting duplicate `client_id`.
        keys = [key for key, _ in fields]
        is_token_path = scope.get("path") == "/token"
        duplicate_rejected = (
            len(keys) != len(set(keys)) if is_token_path else keys.count("client_id") > 1
        )
        if duplicate_rejected or (basic and (
            values.get("client_id", basic[0]) != basic[0] or "client_secret" in values
        )):
            return await JSONResponse({"error": "invalid_request"}, 400)(scope, receive, send)
        try:
            record = await self.provider.managed_connector(client_id, raise_on_error=True)
        except Exception:
            return await JSONResponse(
                {"error": "temporarily_unavailable"},
                503,
                headers={"Retry-After": "5"},
            )(scope, receive, send)
        if record is None:
            return await JSONResponse({"error": "invalid_client"}, 401)(scope, receive, send)
        shim = StaticClientBasicAuthShim(
            self.app, client_id=client_id,
            pkce_verifier=self.provider.managed_connector_pkce_verifier(client_id),
        )
        await shim(scope, receive, send)


def _token_cors(app):
    return CORSMiddleware(
        app, allow_origins=["*"],
        allow_methods=["POST", "OPTIONS"], allow_headers=["Authorization", "Content-Type"],
    )


def install_connector_transport(app, provider):
    """Replace the SDK token route without replacing its grant implementation."""
    handler = TokenHandler(provider, ConnectorAuthenticator(provider))
    token_app = _token_cors(request_response(handler.handle))
    found = False
    for index, route in enumerate(app.routes):
        # Starlette adds HEAD to GET routes. The SDK would treat it as a
        # form submission outside the GET/POST checks in ConnectorCompatibility.
        if isinstance(route, Route) and route.path == "/authorize" and route.methods is not None:
            route.methods.discard("HEAD")
        if getattr(route, "path", None) == "/token":
            app.routes[index] = Route("/token", token_app, methods=["POST", "OPTIONS"])
            found = True
    if not found:
        raise RuntimeError("OAuth SDK token route missing; cannot install connector authentication")
    app.add_middleware(ConnectorCompatibility, provider=provider)
