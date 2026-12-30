"""Runtime connector enrollment through the real SDK authorization/token flow."""
import asyncio
import base64
from datetime import datetime, timezone
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import pytest
from mcp.server.auth.routes import create_auth_routes
from mcp.server.auth.settings import ClientRegistrationOptions
from pydantic import AnyHttpUrl
from starlette.applications import Starlette
from starlette.routing import Route
from starlette.testclient import TestClient

from src import oauth_connectors as registry_module
from src.http_routes import connectors as routes
from src.oauth_connector_transport import install_connector_transport
from src.oauth_connectors import ConnectorRegistry, secret_digest, validate_registration
from src.oauth_provider import GovernanceOAuthProvider

ID = "unitares_connector_" + "a" * 32
SECRET = "random-test-secret"
CALLBACK = "https://client.example/callback/"


class Registry:
    def __init__(self):
        self.record = {"client_id": ID, "name": "My connector", "redirect_uris": [CALLBACK],
                       "secret_hash": secret_digest(SECRET)}
        self.available = True
        self.revoke_calls = []

    async def get(self, client_id):
        if not self.available:
            raise ConnectionError("database unavailable")
        return self.record if self.record and client_id == ID else None

    async def list(self):
        if not self.available:
            raise ConnectionError()
        return [registry_module.public_record(self.record)] if self.record else []

    async def create(self, name, redirects, actor):
        validate_registration(name, redirects)
        if not self.available:
            raise ConnectionError()
        return {"client_id": ID, "client_secret": SECRET, "name": name}

    async def revoke(self, client_id, actor):
        self.revoke_calls.append((client_id, actor))
        if not self.available:
            raise ConnectionError("database unavailable")
        if client_id != ID or self.record is None:
            return False
        self.record = None
        return True


def provider(registry):
    return GovernanceOAuthProvider(auto_approve=False, connector_registry=registry)


def client_app(p):
    app = Starlette(routes=create_auth_routes(
        p, AnyHttpUrl("https://server.example"),
        client_registration_options=ClientRegistrationOptions(enabled=False),
    ))
    install_connector_transport(app, p)
    return TestClient(app)


def code(client, **extra):
    response = client.get("/authorize", params={
        "client_id": ID, "redirect_uri": CALLBACK, "response_type": "code", **extra,
    }, follow_redirects=False)
    assert response.status_code == 302, response.text
    return parse_qs(urlsplit(response.headers["location"]).query)["code"][0]


def exchange(client, auth_code, secret=SECRET, basic=False, **extra):
    data = {"grant_type": "authorization_code", "code": auth_code, "redirect_uri": CALLBACK, **extra}
    headers = {}
    if basic:
        headers["Authorization"] = "Basic " + base64.b64encode(f"{ID}:{secret}".encode()).decode()
    else:
        data.update(client_id=ID, client_secret=secret)
    return client.post("/token", data=data, headers=headers)


@pytest.mark.parametrize("basic", [False, True])
def test_created_client_can_authorize_without_restart_and_refresh(basic):
    registry = Registry()
    p = provider(registry)
    client = client_app(p)
    response = exchange(client, code(client), basic=basic)
    assert response.status_code == 200, response.text
    tokens = response.json()
    assert "access_token" in tokens
    refreshed = client.post("/token", data={
        "client_id": ID, "client_secret": SECRET, "grant_type": "refresh_token",
        "refresh_token": tokens["refresh_token"],
    })
    assert refreshed.status_code == 200
    assert ID not in p._clients  # no stale managed credential cached as DCR
    # A fresh provider sees the same durable registration.
    other = client_app(provider(registry))
    assert exchange(other, code(other)).status_code == 200


@pytest.mark.parametrize("wrong", ["", "wrong", secret_digest(SECRET)])
def test_secret_required_and_stored_hash_is_not_a_password(wrong):
    client = client_app(provider(Registry()))
    assert exchange(client, code(client), secret=wrong).status_code == 401


def test_supplied_pkce_is_preserved_and_wrong_verifier_rejected():
    import hashlib
    verifier = "v" * 64
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    client = client_app(provider(Registry()))
    auth_code = code(client, code_challenge=challenge, code_challenge_method="S256")
    assert exchange(client, auth_code, code_verifier="wrong").status_code == 400
    assert exchange(client, auth_code, code_verifier=verifier).status_code == 200


def test_authorize_rejects_implicit_head_without_changing_discovery_or_preflight():
    client = client_app(provider(Registry()))
    response = client.head("/authorize", follow_redirects=False)
    assert response.status_code == 405
    assert {method.strip() for method in response.headers["allow"].split(",")} == {"GET", "POST"}
    assert client.head("/.well-known/oauth-authorization-server").status_code == 200
    preflight = client.options("/token", headers={
        "Origin": "https://client.example", "Access-Control-Request-Method": "POST",
    })
    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == "*"


def test_origin_only_resource_matches_browser_url_in_metadata_and_provider():
    # OAuth settings are built at import time. Use a fresh interpreter so the
    # test exercises production startup without reloading the shared server.
    import os
    import subprocess
    import sys
    from pathlib import Path

    env = {k: v for k, v in os.environ.items() if not k.startswith("UNITARES_OAUTH_")}
    env.update(UNITARES_OAUTH_ISSUER_URL="https://issuer.example",
               UNITARES_OAUTH_RESOURCE_URL="https://server.example")
    script = """
from mcp.server.auth.routes import create_protected_resource_routes
from starlette.applications import Starlette
from starlette.testclient import TestClient
from src.mcp_server import _auth_settings, _oauth_provider

routes = create_protected_resource_routes(
    _auth_settings.resource_server_url, [_auth_settings.issuer_url],
)
metadata = TestClient(Starlette(routes=routes)).get("/.well-known/oauth-protected-resource")
assert metadata.json()["resource"] == _oauth_provider.resource_url == "https://server.example/"
"""
    subprocess.run([sys.executable, "-c", script], cwd=Path(__file__).resolve().parents[1],
                   env=env, check=True, timeout=120)


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_every_explicit_resource_must_match_the_configured_target(method):
    url = "https://server.example/mcp"
    client = client_app(GovernanceOAuthProvider(connector_registry=Registry(), resource_url=url))
    fields = {"client_id": ID, "redirect_uri": CALLBACK, "response_type": "code"}
    for bad in ("", url + "/", "https://other.example/mcp", [url + "/", url]):
        fields["resource"] = bad
        args = {"params": fields} if method == "GET" else {"data": fields}
        response = client.request(method, "/authorize", **args, follow_redirects=False)
        assert response.status_code == 400
        assert response.json()["error"] == "invalid_target"


def test_wrong_token_target_does_not_consume_code_or_refresh_grant():
    url = "https://server.example/mcp"
    p = GovernanceOAuthProvider(connector_registry=Registry(), resource_url=url)
    client = client_app(p)
    grant = code(client, resource=url)
    denied = exchange(client, grant, resource=url + "/")
    assert denied.status_code == 400 and denied.json()["error"] == "invalid_target"
    tokens = exchange(client, grant, resource=url).json()
    fields = {"client_id": ID, "client_secret": SECRET, "grant_type": "refresh_token",
              "refresh_token": tokens["refresh_token"]}
    denied = client.post("/token", data={**fields, "resource": "https://other.example/mcp"},
                         headers={"Origin": "https://client.example"})
    assert denied.status_code == 400 and denied.json()["error"] == "invalid_target"
    assert denied.headers["access-control-allow-origin"] == "*"
    rotated = client.post("/token", data=fields).json()
    assert asyncio.run(p.load_access_token(rotated["access_token"])).resource == url


def test_legacy_multipart_grants_obey_the_same_resource_check():
    from src.oauth_provider import build_static_client

    url = "https://server.example/mcp"
    p = GovernanceOAuthProvider(resource_url=url, connector_registry=Registry(),
        static_clients=[build_static_client("legacy", "legacy-secret", [CALLBACK])])
    client = client_app(p)
    fields = {"client_id": "legacy", "client_secret": "legacy-secret",
              "grant_type": "refresh_token", "refresh_token": "unknown"}
    for target, error in [(url + "/", "invalid_target"), (url, "invalid_grant")]:
        response = client.post("/token", files={
            key: (None, value) for key, value in {**fields, "resource": target}.items()
        })
        assert response.status_code == 400 and response.json()["error"] == error


@pytest.mark.asyncio
async def test_managed_fallback_challenge_is_bound_to_server_secret():
    registry = Registry()

    async def challenge(server_secret):
        p = GovernanceOAuthProvider(secret=server_secret, connector_registry=registry)
        with client_app(p) as client:
            auth_code = code(client)
            entry = await p.load_authorization_code(await p.get_client(ID), auth_code)
            assert entry is not None
            return entry.code_challenge

    original = await challenge("test-server-key-a")
    assert original == await challenge("test-server-key-a")
    assert original != await challenge("test-server-key-b")


@pytest.mark.asyncio
async def test_revocation_and_database_outage_reject_cached_access_and_refresh():
    registry = Registry()
    p = provider(registry)
    client = client_app(p)
    token = exchange(client, code(client)).json()
    assert await p.load_access_token(token["access_token"])
    registry.available = False
    assert await p.load_access_token(token["access_token"]) is None
    outage = exchange(client, "unused")
    assert outage.status_code == 503
    assert outage.json()["error"] == "temporarily_unavailable"
    registry.available = True
    assert await p.load_access_token(token["access_token"])
    await registry.revoke(ID, "operator")
    assert await p.load_access_token(token["access_token"]) is None
    assert client.post("/token", data={"client_id": ID, "client_secret": SECRET,
        "grant_type": "refresh_token", "refresh_token": token["refresh_token"]}).status_code == 401


def test_exact_callback_and_conflicting_credentials_rejected():
    client = client_app(provider(Registry()))
    response = client.get("/authorize", params={"client_id": ID, "response_type": "code",
        "redirect_uri": CALLBACK.rstrip("/")}, follow_redirects=False)
    assert response.status_code == 400
    auth = "Basic " + base64.b64encode(f"{ID}:{SECRET}".encode()).decode()
    response = client.post("/token", headers={"Authorization": auth}, data={
        "client_id": ID, "client_secret": SECRET, "grant_type": "refresh_token", "refresh_token": "fake",
    })
    assert response.status_code == 400


@pytest.mark.parametrize("uri", ["https://example.com/*", "https://example.com/#fragment",
    "http://remote.example/callback", "https://user:secret@example.com/callback",
    "https://example.com/call back", "https://example.com:bad/callback", "javascript:alert(1)",
    "https://exa<mple.com/cb"])
def test_invalid_redirects(uri):
    with pytest.raises(ValueError):
        validate_registration("App", [uri])


@pytest.mark.parametrize("uri", [CALLBACK, "http://127.0.0.1:4242/callback", "http://[::1]:4242/callback"])
def test_redirects_are_kept_exact(uri):
    assert validate_registration(" App ", [uri]) == ("App", [uri])


@pytest.mark.asyncio
async def test_registry_persists_hash_and_only_create_returns_secret(monkeypatch):
    captured = {}
    class Connection:
        async def fetchrow(self, query, *args, **kwargs):
            captured["args"] = args
            return {"client_id": args[0], "name": args[1], "redirect_uris": args[3],
                    "created_at": datetime.now(timezone.utc), "revoked_at": None}
        async def fetch(self, query, *args, **kwargs):
            return [{"client_id": ID, "name": "App", "redirect_uris": f'["{CALLBACK}"]',
                     "secret_hash": secret_digest(SECRET),
                     "created_at": datetime.now(timezone.utc), "revoked_at": None}]
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
    monkeypatch.setattr(registry_module, "get_db", lambda: SimpleNamespace(acquire=lambda **kwargs: Connection()))
    result = await ConnectorRegistry().create("App", [CALLBACK], "operator")
    assert captured["args"][2] == secret_digest(result["client_secret"])
    assert result["client_secret"] not in captured["args"]
    assert "secret_hash" not in result
    listed = await ConnectorRegistry().list()
    assert len(listed) == 1
    assert listed[0]["client_id"] == ID
    assert "secret_hash" not in listed[0]
    assert "client_secret" not in listed[0]


def management_client(monkeypatch, registry, *, operator=False, session=False, fresh=False):
    monkeypatch.setattr(routes.dashboard_auth, "_operator_token_authorized", lambda r: operator)
    monkeypatch.setattr(routes.dashboard_auth, "dashboard_session_authenticated", lambda r: session)
    monkeypatch.setattr(routes.dashboard_auth, "dashboard_session_is_fresh", lambda r: fresh)
    monkeypatch.setattr(routes.dashboard_auth, "dashboard_session_write_authorized",
                        lambda r: session and r.headers.get("x-unitares-csrf") == "1")
    async def handler(request):
        request.state.oauth_provider = provider(registry)
        request.state.oauth_issuer = "https://server.example"
        request.state.oauth_resource = "https://server.example/mcp/"
        return await routes.http_connectors(request)
    return TestClient(Starlette(routes=[
        Route("/auth/connectors", handler, methods=["GET", "POST"]),
        Route("/auth/connectors/{client_id}/revoke", handler, methods=["POST"]),
    ]))


def test_management_refuses_agent_bearer_and_cross_origin(monkeypatch):
    client = management_client(monkeypatch, Registry())
    assert client.get("/auth/connectors", headers={"Authorization": "Bearer agent"}).status_code == 403
    client = management_client(monkeypatch, Registry(), operator=True)
    assert client.post("/auth/connectors", headers={"Origin": "https://evil.example"}, json={}).status_code == 403


def test_management_requires_fresh_session_and_csrf(monkeypatch):
    payload = {"name": "App", "redirect_uris": [CALLBACK]}
    client = management_client(monkeypatch, Registry(), session=True, fresh=False)
    stale = client.post("/auth/connectors", headers={"X-Unitares-Csrf": "1"}, json=payload)
    assert stale.status_code == 403
    assert stale.json()["signin_url"] == "/auth/signin?stepup=1&next=%2F%23connectors"
    client = management_client(monkeypatch, Registry(), session=True, fresh=True)
    assert client.post("/auth/connectors", json=payload).status_code == 403
    response = client.post("/auth/connectors", headers={"X-Unitares-Csrf": "1"}, json=payload)
    assert response.status_code == 201
    assert response.headers["cache-control"] == "no-store"
    assert response.json()["client_secret"] == SECRET
    listed = client.get("/auth/connectors")
    assert listed.json()["connectors"][0]["client_id"] == ID
    assert SECRET not in listed.text
    assert secret_digest(SECRET) not in listed.text


def test_management_storage_failure_never_claims_success(monkeypatch):
    registry = Registry()
    registry.available = False
    client = management_client(monkeypatch, registry, operator=True)
    response = client.post("/auth/connectors", json={"name": "App", "redirect_uris": [CALLBACK]})
    assert response.status_code == 503
    assert "client_secret" not in response.text


def test_revoke_of_missing_connector_returns_actionable_error(monkeypatch):
    registry = Registry()
    registry.record = None
    client = management_client(monkeypatch, registry, operator=True)
    response = client.post(f"/auth/connectors/{ID}/revoke")
    assert response.status_code == 404
    assert response.json() == {
        "success": False,
        "error": "Connector is already disabled or no longer exists. Refresh the list before trying again.",
    }


def test_local_dashboard_operator_origin_is_accepted(monkeypatch):
    client = management_client(monkeypatch, Registry(), operator=True)
    response = client.post("/auth/connectors", headers={"Origin": "http://testserver"},
                           json={"name": "App", "redirect_uris": [CALLBACK]})
    assert response.status_code == 201


def test_legacy_client_multipart_token_requests_still_reach_sdk():
    from src.oauth_provider import build_static_client
    p = GovernanceOAuthProvider(auto_approve=False, connector_registry=Registry(),
        static_clients=[build_static_client("legacy", "legacy-secret", [CALLBACK])])
    client = client_app(p)
    response = client.post("/token", files={key: (None, value) for key, value in {
        "client_id": "legacy", "client_secret": "legacy-secret",
        "grant_type": "refresh_token", "refresh_token": "unknown",
    }.items()})
    assert response.status_code == 400
    assert response.json()["error"] == "invalid_grant"  # authenticated, SDK processed grant


def test_literal_semicolon_is_rejected_only_for_managed_clients():
    from src.oauth_provider import build_static_client

    p = GovernanceOAuthProvider(auto_approve=False, connector_registry=Registry(),
        static_clients=[build_static_client("legacy", "legacy-secret", [CALLBACK])])
    client = client_app(p)
    tokens = exchange(client, code(client)).json()
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    legacy = client.post("/token", headers=headers,
        content="client_id=legacy&client_secret=legacy-secret&grant_type=refresh_token&refresh_token=unknown;value")
    assert legacy.status_code == 400
    assert legacy.json()["error"] == "invalid_grant"  # SDK handled the legacy request

    managed = client.post("/token", headers=headers,
        content=f"client_id={ID}&client_secret={SECRET}&grant_type=refresh_token&refresh_token=unknown;value")
    assert managed.status_code == 400
    assert managed.json()["error"] == "invalid_request"

    # Semicolon-delimited managed client_id hidden behind a non-managed & field,
    # Basic header, or percent-encoding must also be rejected as invalid_request
    # rather than reaching ConnectorAuthenticator's semicolon-splitting form parser.
    smuggled = client.post("/token", headers=headers, content=(
        f"grant_type=refresh_token&refresh_token={tokens['refresh_token']}"
        f"&client_id=legacy&z=1;client_id={ID};client_secret={SECRET}"
    ))
    assert smuggled.status_code == 400
    assert smuggled.json()["error"] == "invalid_request"

    encoded_id = "unitares_%63onnector_" + "a" * 32
    pct_smuggled = client.post("/token", headers=headers, content=(
        f"grant_type=refresh_token&refresh_token={tokens['refresh_token']}"
        f"&z=1;%63lient_id={encoded_id};client_secret={SECRET}"
    ))
    assert pct_smuggled.status_code == 400
    assert pct_smuggled.json()["error"] == "invalid_request"

    basic_legacy = base64.b64encode(b"legacy:legacy-secret").decode("ascii")
    basic_smuggled = client.post(
        "/token",
        headers={**headers, "Authorization": f"Basic {basic_legacy}"},
        content=f"grant_type=refresh_token&refresh_token={tokens['refresh_token']};client_id={ID};client_secret={SECRET}",
    )
    assert basic_smuggled.status_code == 400
    assert basic_smuggled.json()["error"] == "invalid_request"


def test_managed_multipart_cannot_bypass_client_authentication():
    client = client_app(provider(Registry()))
    response = client.post("/token", files={key: (None, value) for key, value in {
        "client_id": ID, "client_secret": secret_digest(SECRET),
        "grant_type": "refresh_token", "refresh_token": "unknown",
    }.items()})
    assert response.status_code == 401


@pytest.mark.asyncio
async def test_persisted_tokens_after_restart_are_denied_on_connector_revocation():
    from tests.test_oauth_persistence import _DictStore
    registry, store = Registry(), _DictStore()
    first = GovernanceOAuthProvider(auto_approve=False, connector_registry=registry, store=store)
    client = client_app(first)
    tokens = exchange(client, code(client)).json()
    restarted = GovernanceOAuthProvider(auto_approve=False, connector_registry=registry, store=store)
    info = await restarted.get_client(ID)
    assert await restarted.load_access_token(tokens["access_token"])
    assert await restarted.load_refresh_token(info, tokens["refresh_token"])
    assert f"client:{ID}" not in store.data  # no alternate DCR authority
    await registry.revoke(ID, "operator")
    assert await restarted.load_access_token(tokens["access_token"]) is None
    assert await restarted.load_refresh_token(info, tokens["refresh_token"]) is None


@pytest.fixture
def management_app(monkeypatch):
    from src import dashboard_auth, http_api
    cookie = "synthetic-dashboard-session"
    session = {"row": {"created_at": datetime.now(timezone.utc),
                       "last_seen_at": datetime.now(timezone.utc),
                       "session_hash": dashboard_auth._sha256(cookie)}}
    class Connection:
        async def fetchrow(self, query, digest):
            assert digest == dashboard_auth._sha256(cookie)
            return session["row"]
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
    monkeypatch.setattr(dashboard_auth, "get_db", lambda: SimpleNamespace(acquire=Connection))
    monkeypatch.setenv("UNITARES_OPERATOR_TOKENS", "synthetic-operator-token")
    registry = Registry()
    p = provider(registry)
    app = Starlette()
    http_api.register_http_routes(app, server_ready_fn=lambda: True, server_start_time=0,
        server_version="test", has_streamable_http=True, mount_route_packs=False,
        oauth_provider=p, oauth_settings=SimpleNamespace(
            issuer_url="https://server.example", resource_server_url="https://server.example/mcp/"))
    return SimpleNamespace(client=TestClient(app), registry=registry, provider=p,
                           session=session, cookie=cookie)


def test_management_through_real_session_and_operator_middleware(management_app):
    from datetime import timedelta
    from src import dashboard_auth
    client = management_app.client
    payload = {"name": "App", "redirect_uris": [CALLBACK]}
    assert client.post("/auth/connectors", json=payload).status_code == 403
    assert client.post("/auth/connectors", headers={"Authorization": "Bearer synthetic-operator-token"}, json=payload).status_code == 403
    assert client.post("/auth/connectors", headers={"X-Unitares-Operator": "synthetic-operator-token", "Origin": "http://testserver"}, json=payload).status_code == 201
    client.cookies.set(dashboard_auth.SESSION_COOKIE, management_app.cookie)
    assert client.get("/auth/connectors").json()["server_url"] == "https://server.example/mcp/"
    assert client.post("/auth/connectors", json=payload).status_code == 403
    headers = {"X-Unitares-Csrf": "1", "Origin": "http://testserver"}
    assert client.post("/auth/connectors", headers=headers, json=payload).status_code == 201
    management_app.session["row"]["created_at"] -= timedelta(seconds=dashboard_auth.STEP_UP_TTL_SECONDS + 1)
    assert client.post("/auth/connectors", headers=headers, json=payload).status_code == 403
    management_app.session["row"] = None
    assert client.get("/auth/connectors").status_code == 403


@pytest.mark.parametrize("auth", ["anonymous", "agent_bearer", "operator_bearer", "invalid_operator",
                                 "missing_csrf", "stale_session", "expired_session",
                                 "foreign_origin_session", "foreign_origin_operator"])
def test_revoke_route_rejects_unauthorized_requests_before_mutation(management_app, auth):
    from datetime import timedelta
    from src import dashboard_auth
    client = management_app.client
    headers = {"Origin": "http://testserver"}
    if auth == "agent_bearer":
        headers["Authorization"] = "Bearer agent"
    elif auth == "operator_bearer":
        headers["Authorization"] = "Bearer synthetic-operator-token"
    elif auth == "invalid_operator":
        headers["X-Unitares-Operator"] = "invalid-operator-token"
    elif auth == "foreign_origin_operator":
        headers.update({"X-Unitares-Operator": "synthetic-operator-token", "Origin": "https://evil.example"})
    elif auth != "anonymous":
        client.cookies.set(dashboard_auth.SESSION_COOKIE, management_app.cookie)
        if auth != "missing_csrf":
            headers["X-Unitares-Csrf"] = "1"
        if auth == "stale_session":
            management_app.session["row"]["created_at"] -= timedelta(seconds=dashboard_auth.STEP_UP_TTL_SECONDS + 1)
        elif auth == "expired_session":
            management_app.session["row"] = None
        elif auth == "foreign_origin_session":
            headers["Origin"] = "https://evil.example"
    response = client.post(f"/auth/connectors/{ID}/revoke", headers=headers)
    assert response.status_code == 403
    assert response.headers["cache-control"] == "no-store"
    assert management_app.registry.revoke_calls == []
    assert management_app.registry.record is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("auth", ["operator", "session"])
async def test_http_revoke_denies_cached_and_restarted_tokens(management_app, auth):
    from src import dashboard_auth
    from tests.test_oauth_persistence import _DictStore
    store = _DictStore()
    p = management_app.provider
    p._store = store
    oauth_client = client_app(p)
    tokens = exchange(oauth_client, code(oauth_client)).json()
    assert await p.load_access_token(tokens["access_token"])
    restarted = GovernanceOAuthProvider(auto_approve=False, connector_registry=management_app.registry, store=store)
    info = await restarted.get_client(ID)
    assert await restarted.load_access_token(tokens["access_token"])
    headers = {"Origin": "http://testserver"}
    if auth == "operator":
        headers["X-Unitares-Operator"] = "synthetic-operator-token"
        actor = "operator_credential"
    else:
        management_app.client.cookies.set(dashboard_auth.SESSION_COOKIE, management_app.cookie)
        headers["X-Unitares-Csrf"] = "1"
        actor = "dashboard_session:" + dashboard_auth._sha256(management_app.cookie).hex()
    response = management_app.client.post(f"/auth/connectors/{ID}/revoke", headers=headers)
    assert response.status_code == 200
    assert response.json() == {"success": True}
    assert response.headers["cache-control"] == "no-store"
    assert management_app.registry.revoke_calls == [(ID, actor)]
    assert await p.load_access_token(tokens["access_token"]) is None
    assert await p.load_refresh_token(info, tokens["refresh_token"]) is None
    assert await restarted.load_access_token(tokens["access_token"]) is None
    assert await restarted.load_refresh_token(info, tokens["refresh_token"]) is None


def test_http_revoke_storage_failure_never_claims_success(management_app):
    management_app.registry.available = False
    response = management_app.client.post(f"/auth/connectors/{ID}/revoke", headers={
        "X-Unitares-Operator": "synthetic-operator-token", "Origin": "http://testserver",
    })
    assert response.status_code == 503
    assert response.headers["cache-control"] == "no-store"
    assert "success" not in response.json()
    assert SECRET not in response.text
    assert management_app.registry.record is not None


def test_sdk_revocation_endpoint_is_not_mounted_by_default():
    client = client_app(provider(Registry()))
    assert client.post("/revoke", data={"client_id": ID, "token": "synthetic-token"}).status_code == 404


def test_management_deeply_nested_json_returns_400_and_storage_failure_logs(monkeypatch, caplog):
    import logging

    registry = Registry()
    client = management_client(monkeypatch, registry, operator=True)
    deeply_nested = b"[" * 15000
    nested = client.post(
        "/auth/connectors",
        headers={"Content-Type": "application/json"},
        content=deeply_nested,
    )
    assert nested.status_code == 400
    assert nested.json() == {"error": "Invalid JSON body."}

    with monkeypatch.context() as mp:
        mp.setattr(routes.json, "loads", lambda _raw: (_ for _ in ()).throw(RecursionError()))
        rec_err = client.post(
            "/auth/connectors",
            headers={"Content-Type": "application/json"},
            content=b"{}",
        )
    assert rec_err.status_code == 400
    assert rec_err.json() == {"error": "Invalid JSON body."}

    registry.available = False
    with caplog.at_level(logging.WARNING, logger="src.http_routes.connectors"):
        outage = client.get("/auth/connectors")
    assert outage.status_code == 503
    assert any("Connector registry operation failed (ConnectionError)" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_managed_connector_outage_logs_are_rate_limited(monkeypatch, caplog):
    import logging
    from src import oauth_provider as op_mod

    budget = op_mod._LineBudget(per_window=2, window=60.0)
    monkeypatch.setattr(op_mod, "_CONNECTOR_LOG_BUDGET", budget)
    registry = Registry()
    registry.available = False
    p = provider(registry)
    with caplog.at_level(logging.WARNING, logger="src.oauth_provider"):
        for _ in range(5):
            assert await p.managed_connector(ID) is None
    warnings = [r.message for r in caplog.records if "Connector registry unavailable" in r.message]
    assert len(warnings) == 2


@pytest.mark.asyncio
async def test_sdk_default_authenticator_fails_closed_for_managed_client():
    from mcp.server.auth.middleware.client_auth import AuthenticationError, ClientAuthenticator
    from starlette.requests import Request

    p = provider(Registry())
    body = f"client_id={ID}&client_secret={SECRET}&grant_type=refresh_token&refresh_token=unused".encode()
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.request", "body": b"", "more_body": False}

    req = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/token",
            "headers": [(b"content-type", b"application/x-www-form-urlencoded")],
        },
        receive,
    )
    with pytest.raises(AuthenticationError, match="no stored secret"):
        await ClientAuthenticator(p).authenticate_request(req)


def test_authorize_allows_repeated_rfc8707_resource_params_but_rejects_duplicate_client_id():
    client = client_app(provider(Registry()))
    ok = client.get(
        "/authorize",
        params=[
            ("client_id", ID),
            ("redirect_uri", CALLBACK),
            ("response_type", "code"),
            ("resource", "https://server.example/mcp/"),
            ("resource", "https://server.example/other/"),
        ],
        follow_redirects=False,
    )
    assert ok.status_code == 302
    redirect_params = parse_qs(urlsplit(ok.headers["location"]).query)
    assert "code" in redirect_params
    assert "error" not in redirect_params

    dup_client = client.get(
        "/authorize",
        params=[
            ("client_id", ID),
            ("client_id", ID),
            ("redirect_uri", CALLBACK),
            ("response_type", "code"),
        ],
        follow_redirects=False,
    )
    assert dup_client.status_code == 400
    assert dup_client.json() == {"error": "invalid_request"}


def test_token_refresh_reuses_middleware_connector_lookup_against_mid_request_outage():
    registry = Registry()
    client = client_app(provider(registry))
    tokens = exchange(client, code(client)).json()

    calls = 0
    real_get = registry.get

    async def flaky_get(client_id):
        nonlocal calls
        calls += 1
        if calls > 1:
            raise ConnectionError("pool exhausted mid-request")
        return await real_get(client_id)

    registry.get = flaky_get
    refreshed = client.post(
        "/token",
        data={
            "client_id": ID,
            "client_secret": SECRET,
            "grant_type": "refresh_token",
            "refresh_token": tokens["refresh_token"],
        },
    )
    assert refreshed.status_code == 200
    assert calls == 1

    # When the first lookup itself fails, the client receives retryable 503.
    outage = client.post(
        "/token",
        data={
            "client_id": ID,
            "client_secret": SECRET,
            "grant_type": "refresh_token",
            "refresh_token": refreshed.json()["refresh_token"],
        },
    )
    assert outage.status_code == 503
    assert outage.json() == {"error": "temporarily_unavailable"}


def test_mcp_bearer_gate_returns_503_on_connector_registry_blip_without_double_lookup(monkeypatch):
    from mcp.server.auth.middleware.bearer_auth import BearerAuthBackend
    from mcp.server.auth.provider import ProviderTokenVerifier
    from starlette.middleware import Middleware
    from starlette.middleware.authentication import AuthenticationMiddleware
    from starlette.responses import JSONResponse
    from starlette.routing import Mount

    from src.services.mcp_transport_service import McpAuthConfig, make_streamable_mcp_asgi

    monkeypatch.delenv("UNITARES_MCP_BEARER_TOKENS", raising=False)
    registry = Registry()
    p = provider(registry)
    auth_client = client_app(p)
    tokens = exchange(auth_client, code(auth_client)).json()

    class _DummySessionManager:
        async def handle_request(self, scope, receive, send):
            await JSONResponse({"ok": True})(scope, receive, send)

    app = Starlette(
        routes=[
            *create_auth_routes(
                p,
                AnyHttpUrl("https://server.example"),
                client_registration_options=ClientRegistrationOptions(enabled=False),
            ),
            Mount(
                "/mcp",
                app=make_streamable_mcp_asgi(
                    _DummySessionManager(),
                    auth_config=McpAuthConfig(oauth_provider=p),
                ),
            ),
        ],
        middleware=[
            Middleware(
                AuthenticationMiddleware,
                backend=BearerAuthBackend(ProviderTokenVerifier(p)),
            )
        ],
    )
    install_connector_transport(app, p)
    mcp_client = TestClient(app)

    calls = 0
    real_get = registry.get

    async def counting_get(client_id):
        nonlocal calls
        calls += 1
        return await real_get(client_id)

    registry.get = counting_get
    headers = {"Authorization": f"Bearer {tokens['access_token']}"}

    ok = mcp_client.post("/mcp/", headers=headers)
    assert ok.status_code == 200
    assert calls == 1

    # Postgres blip -> 503 temporarily_unavailable (not 401), single DB attempt
    registry.available = False
    blip = mcp_client.post("/mcp/", headers=headers)
    assert blip.status_code == 503
    assert blip.headers["retry-after"] == "5"
    assert blip.json()["error"] == "temporarily_unavailable"
    assert calls == 2

    # Break-glass static bearer allowlist still overrides a connector outage
    monkeypatch.setenv("UNITARES_MCP_BEARER_TOKENS", "break-glass-token")
    override = mcp_client.post(
        "/mcp/", headers={"Authorization": "Bearer break-glass-token"}
    )
    assert override.status_code == 200

    # Revoked connector when DB recovers -> 401 unauthorized
    monkeypatch.delenv("UNITARES_MCP_BEARER_TOKENS", raising=False)
    registry.available = True
    registry.record = None
    revoked = mcp_client.post("/mcp/", headers=headers)
    assert revoked.status_code == 401


def test_static_client_rejects_reserved_managed_connector_prefix(caplog):
    from mcp.shared.auth import OAuthClientInformationFull

    from src.oauth_provider import build_static_client

    with caplog.at_level("ERROR"):
        with pytest.raises(ValueError, match="unitares_connector_"):
            build_static_client(
                "unitares_connector_custom", "s3cret", ["https://client.example/cb"]
            )
    assert "reserved unitares_connector_ prefix" in caplog.text
    assert "s3cret" not in caplog.text

    caplog.clear()
    raw_static = OAuthClientInformationFull(
        client_id="unitares_connector_custom",
        client_secret="s3cret",
        redirect_uris=["https://client.example/cb"],
        token_endpoint_auth_method="client_secret_post",
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
    )
    with caplog.at_level("ERROR"):
        with pytest.raises(ValueError, match="unitares_connector_"):
            GovernanceOAuthProvider(static_clients=[raw_static])
    assert "reserved unitares_connector_ prefix" in caplog.text


@pytest.mark.asyncio
async def test_request_connector_cache_not_inherited_by_spawned_tasks():
    from src.oauth_provider import _REQUEST_CONNECTOR_CACHE

    registry = Registry()
    calls = 0
    real_get = registry.get

    async def counting_get(client_id):
        nonlocal calls
        calls += 1
        return await real_get(client_id)

    registry.get = counting_get
    p = provider(registry)
    token = _REQUEST_CONNECTOR_CACHE.set((asyncio.current_task(), {}))
    try:
        assert await p.managed_connector(ID) is not None
        assert await p.managed_connector(ID) is not None
        assert calls == 1

        registry.record = None
        # Parent task keeps its per-request snapshot until reset; a spawned
        # child task (which copies ContextVars) must not inherit it.
        assert await p.managed_connector(ID) is not None
        assert await asyncio.create_task(p.managed_connector(ID)) is None
        assert calls == 2
    finally:
        _REQUEST_CONNECTOR_CACHE.reset(token)


def test_connectors_route_distinguishes_oauth_startup_failure_from_unconfigured(monkeypatch):
    from starlette.applications import Starlette
    from starlette.testclient import TestClient

    from src import http_api
    from src.services.mcp_transport_service import McpAuthConfig, _register_application_routes

    monkeypatch.setenv("UNITARES_OPERATOR_TOKENS", "synthetic-operator-token")
    headers = {"X-Unitares-Operator": "synthetic-operator-token"}

    unconfigured_app = Starlette()
    http_api.register_http_routes(
        unconfigured_app,
        server_ready_fn=lambda: True,
        server_start_time=0,
        server_version="test",
        has_streamable_http=True,
        mount_route_packs=False,
        oauth_provider=None,
        oauth_settings=None,
        oauth_setup_failed=False,
    )
    r_unconfigured = TestClient(unconfigured_app).get("/auth/connectors", headers=headers)
    assert r_unconfigured.status_code == 503
    assert "OAuth is not configured on this server" in r_unconfigured.json()["error"]
    # The link must name a setup page that exists in this repository.
    from pathlib import Path

    assert r_unconfigured.json()["setup_url"] == routes._SETUP_URL
    assert routes._SETUP_URL.endswith("/" + routes._SETUP_DOC)
    assert (Path(__file__).resolve().parents[1] / routes._SETUP_DOC).is_file()

    failed_app = Starlette()
    _register_application_routes(
        failed_app,
        mcp=SimpleNamespace(name="unitares"),
        session_manager=SimpleNamespace(handle_request=lambda *_a, **_k: None),
        auth_config=McpAuthConfig(oauth_provider=None, auth_settings=None, gate_unavailable=True),
        server_ready_fn=lambda: True,
        server_start_time=0,
        server_version="test",
        server_build_sha="test",
    )
    r_failed = TestClient(failed_app).get("/auth/connectors", headers=headers)
    assert r_failed.status_code == 503
    err = r_failed.json()["error"]
    assert "OAuth startup failed on this server" in err
    assert r_failed.json()["setup_url"] == routes._SETUP_URL
    assert "not configured" not in err
    assert "unitares_connector_" not in err


def test_dashboard_shows_the_setup_link_from_a_failed_connector_request(tmp_path):
    """Run the dashboard's own request and message code under Node with a 503 reply."""
    import json
    import shutil
    import subprocess
    from pathlib import Path

    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    root = Path(__file__).resolve().parents[1] / "dashboard" / "redesign"
    script = r"""
const fs = require("fs");
const [dataPath, sectionPath, setupUrl] = process.argv.slice(2);
const status = { textContent: "", className: "", children: [],
  append(...parts) { this.children.push(...parts); } };
const stub = () => ({ textContent: "", className: "", hidden: false, disabled: false, value: "",
  addEventListener() {}, replaceChildren() {}, querySelectorAll() { return []; }, append() {} });
const nodes = { "connector-status": status };
global.document = {
  getElementById: (id) => nodes[id] || (nodes[id] = stub()),
  createElement: () => ({}), addEventListener() {}, querySelectorAll() { return []; },
};
global.window = global;
global.addEventListener = () => {};
global.localStorage = { getItem: () => null, setItem() {}, removeItem() {} };
global.sessionStorage = global.localStorage;
global.location = { hash: "#connectors", search: "", origin: "http://127.0.0.1:8767", pathname: "/dashboard", href: "http://127.0.0.1:8767/dashboard" };
global.history = { replaceState() {} };
global.fetch = async () => ({ ok: false, status: 503,
  json: async () => ({ error: "OAuth is not configured on this server.", setup_url: setupUrl }) });
(0, eval)(fs.readFileSync(dataPath, "utf8"));
(0, eval)(fs.readFileSync(sectionPath, "utf8"));
const section = global.Connectors || global.ConnectorsSection;
Promise.resolve(section.load()).then(() => {
  const link = status.children.find((part) => part && part.href);
  console.log(JSON.stringify({ text: status.textContent, href: link && link.href, rel: link && link.rel }));
});
"""
    harness = tmp_path / "harness.js"
    harness.write_text(script, encoding="utf-8")
    out = subprocess.run(
        [node, str(harness), str(root / "data.js"), str(root / "sections" / "connectors.js"), routes._SETUP_URL],
        capture_output=True, text=True, timeout=30, check=True,
    )
    shown = json.loads(out.stdout.strip().splitlines()[-1])
    assert "OAuth is not configured" in shown["text"]
    assert shown["href"] == routes._SETUP_URL
    assert shown["rel"] == "noopener noreferrer"

