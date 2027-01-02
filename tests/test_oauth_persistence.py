"""OAuth state survives a server restart.

gov restarts often (every deploy, every launchd respawn). With tokens held
only in memory, each restart signed every connector out, and Google's
connector needs a manual reconnect to recover. These tests stand a second
provider up on the same store to model the restarted process.
"""

from __future__ import annotations

import json
import time

import pytest
from mcp.server.auth.provider import AuthorizationParams
from mcp.shared.auth import OAuthClientInformationFull

from src.oauth_provider import (
    GovernanceOAuthProvider,
    OAuthStateStore,
    PostgresOAuthStore,
    RedisOAuthStore,
    _digest,
    build_static_client,
)


class _DictStore(OAuthStateStore):
    def __init__(self):
        self.data: dict[str, str] = {}
        self.ttls: dict[str, int] = {}

    async def get(self, key):
        return self.data.get(key)

    async def set(self, key, value, ttl):
        if ttl <= 0:
            return True
        self.data[key] = value
        self.ttls[key] = ttl
        return True

    async def delete(self, *keys):
        for k in keys:
            self.data.pop(k, None)
        return True


def _dcr_client(client_id="dcr-1"):
    return OAuthClientInformationFull(
        client_id=client_id,
        client_secret="dcr-secret",
        redirect_uris=["https://claude.ai/api/mcp/auth_callback"],
    )


async def _sign_in(provider, client, resource=None):
    code_url = await provider.authorize(
        client,
        AuthorizationParams(
            state="s",
            scopes=["mcp:tools"],
            code_challenge="c",
            redirect_uri="https://claude.ai/api/mcp/auth_callback",
            redirect_uri_provided_explicitly=True,
            resource=resource,
        ),
    )
    code = code_url.split("code=")[1].split("&")[0]
    entry = await provider.load_authorization_code(client, code)
    return await provider.exchange_authorization_code(client, entry)


@pytest.mark.asyncio
async def test_tokens_and_dcr_client_survive_a_restart():
    store = _DictStore()
    before = GovernanceOAuthProvider(store=store)
    client = _dcr_client()
    await before.register_client(client)
    tokens = await _sign_in(before, client)

    after = GovernanceOAuthProvider(store=store)  # the restarted process
    reloaded = await after.get_client(client.client_id)
    assert reloaded is not None and reloaded.client_secret == "dcr-secret"
    access = await after.load_access_token(tokens.access_token)
    assert access is not None and access.client_id == client.client_id
    assert access.scopes == ["mcp:tools"]


@pytest.mark.asyncio
async def test_persisted_dcr_client_remains_approved_when_enrollment_closes():
    store = _DictStore()
    before = GovernanceOAuthProvider(store=store)
    client = _dcr_client()
    await before.register_client(client)
    await _sign_in(before, client)

    after = GovernanceOAuthProvider(store=store, auto_approve=False)
    reloaded = await after.get_client(client.client_id)

    assert reloaded is not None
    assert "code=" in await after.authorize(
        reloaded,
        AuthorizationParams(
            state="s",
            scopes=["mcp:tools"],
            code_challenge="c",
            redirect_uri="https://claude.ai/api/mcp/auth_callback",
            redirect_uri_provided_explicitly=True,
        ),
    )


@pytest.mark.asyncio
async def test_slow_first_exchange_restores_pruned_dynamic_client():
    provider = GovernanceOAuthProvider(max_dynamic_clients=1)
    client = _dcr_client()
    await provider.register_client(client)
    redirect = await provider.authorize(
        client,
        AuthorizationParams(
            state="s",
            scopes=["mcp:tools"],
            code_challenge="c",
            redirect_uri="https://claude.ai/api/mcp/auth_callback",
            redirect_uri_provided_explicitly=True,
        ),
    )
    code = redirect.split("code=")[1].split("&")[0]
    entry = await provider.load_authorization_code(client, code)
    replacement = _dcr_client("dcr-2")
    await provider.register_client(replacement)
    assert set(provider._clients) == {replacement.client_id}

    await provider.exchange_authorization_code(client, entry)

    assert await provider.get_client(client.client_id) is client
    assert client.client_id in provider._approved_dynamic_client_ids
    assert set(provider._clients) == {client.client_id}
    assert provider._dynamic_client_count() == 1


@pytest.mark.asyncio
async def test_persisted_client_load_evicts_an_old_cache_entry_without_growing_approval_state():
    store = _DictStore()
    before = GovernanceOAuthProvider(store=store)
    clients = [_dcr_client(f"dcr-{index}") for index in range(3)]
    for client in clients:
        await before.register_client(client)
        await _sign_in(before, client)

    after = GovernanceOAuthProvider(
        store=store,
        auto_approve=False,
        max_dynamic_clients=2,
    )
    for client in clients:
        assert await after.get_client(client.client_id) is not None

    assert len(after._clients) == 2
    assert len(after._approved_dynamic_client_ids) == 2
    assert set(after._approved_dynamic_client_ids) == set(after._dynamic_client_expires_at)


@pytest.mark.asyncio
async def test_refresh_works_after_a_restart_and_is_single_use():
    store = _DictStore()
    before = GovernanceOAuthProvider(store=store)
    client = _dcr_client()
    await before.register_client(client)
    resource = "https://server.example/mcp"
    tokens = await _sign_in(before, client, resource=resource)

    after = GovernanceOAuthProvider(store=store)
    rt = await after.load_refresh_token(client, tokens.refresh_token)
    assert rt is not None
    rotated = await after.exchange_refresh_token(client, rt, [])
    assert (await after.load_access_token(rotated.access_token)).resource == resource

    again = GovernanceOAuthProvider(store=store)
    assert await again.load_refresh_token(client, tokens.refresh_token) is None
    assert await again.load_refresh_token(client, rotated.refresh_token) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("requested", [None, "https://server.example/mcp"])
async def test_resource_survives_restart_and_repeated_rotation(requested):
    store = _DictStore()
    url = "https://server.example/mcp"
    client = _dcr_client()
    provider = GovernanceOAuthProvider(store=store, resource_url=url)
    await provider.register_client(client)
    tokens = await _sign_in(provider, client, resource=requested)
    for _ in range(2):
        provider = GovernanceOAuthProvider(store=store, resource_url=url)
        assert (await provider.load_access_token(tokens.access_token)).resource == url
        refresh = await provider.load_refresh_token(client, tokens.refresh_token)
        assert refresh.resource == url
        tokens = await provider.exchange_refresh_token(client, refresh, [])
        assert (await provider.load_access_token(tokens.access_token)).resource == url


@pytest.mark.asyncio
@pytest.mark.parametrize("old", [None, "https://server.example/mcp/"])
async def test_configured_resource_rejects_unbound_or_different_stored_grants(old):
    store = _DictStore()
    client = _dcr_client()
    before = GovernanceOAuthProvider(store=store, resource_url=old)
    await before.register_client(client)
    tokens = await _sign_in(before, client)
    if old is None:  # Pre-upgrade refresh records have no resource key.
        key = "rt:" + _digest(tokens.refresh_token)
        row = json.loads(store.data[key])
        row.pop("resource", None)
        store.data[key] = json.dumps(row)
    after = GovernanceOAuthProvider(store=store, resource_url="https://server.example/mcp")
    assert await after.load_access_token(tokens.access_token) is None
    assert await after.load_refresh_token(client, tokens.refresh_token) is None


@pytest.mark.asyncio
async def test_persisted_refresh_cache_is_bounded_per_client():
    store = _DictStore()
    before = GovernanceOAuthProvider(store=store)
    first_client = _dcr_client("dcr-1")
    second_client = _dcr_client("dcr-2")
    for client in (first_client, second_client):
        await before.register_client(client)
    first = await _sign_in(before, first_client)
    second = await _sign_in(before, second_client)

    after = GovernanceOAuthProvider(store=store, max_refresh_tokens=1)
    assert await after.load_refresh_token(first_client, first.refresh_token) is not None
    assert await after.load_refresh_token(second_client, second.refresh_token) is not None

    assert set(after._refresh_tokens) == {first.refresh_token, second.refresh_token}


@pytest.mark.asyncio
async def test_the_store_never_holds_a_raw_token():
    store = _DictStore()
    provider = GovernanceOAuthProvider(store=store)
    client = _dcr_client()
    await provider.register_client(client)
    tokens = await _sign_in(provider, client)
    blob = json.dumps(store.data)
    assert tokens.access_token not in blob
    assert tokens.refresh_token not in blob


@pytest.mark.asyncio
async def test_ttls_follow_token_lifetimes():
    store = _DictStore()
    provider = GovernanceOAuthProvider(store=store, access_token_ttl=3600, refresh_token_ttl=604800)
    client = _dcr_client()
    await provider.register_client(client)
    await _sign_in(provider, client)
    at_ttl = next(v for k, v in store.ttls.items() if k.startswith("at:"))
    rt_ttl = next(v for k, v in store.ttls.items() if k.startswith("rt:"))
    assert 3590 <= at_ttl <= 3600
    assert 604790 <= rt_ttl <= 604800


@pytest.mark.asyncio
async def test_an_expired_persisted_access_token_is_refused():
    store = _DictStore()
    provider = GovernanceOAuthProvider(store=store)
    client = _dcr_client()
    await provider.register_client(client)
    tokens = await _sign_in(provider, client)
    key = next(k for k in store.data if k.startswith("at:"))
    data = json.loads(store.data[key])
    data["expires_at"] = int(time.time()) - 1
    store.data[key] = json.dumps(data)

    after = GovernanceOAuthProvider(store=store)
    assert await after.load_access_token(tokens.access_token) is None


@pytest.mark.asyncio
async def test_revocation_survives_a_restart():
    """A restarted process cannot enumerate unloaded refresh tokens, so an
    access-token revocation leaves a per-client marker they are checked against."""
    store = _DictStore()
    before = GovernanceOAuthProvider(store=store)
    client = _dcr_client()
    await before.register_client(client)
    tokens = await _sign_in(before, client)

    middle = GovernanceOAuthProvider(store=store)
    access = await middle.load_access_token(tokens.access_token)
    await middle.revoke_token(access)

    after = GovernanceOAuthProvider(store=store)
    assert await after.load_access_token(tokens.access_token) is None
    assert await after.load_refresh_token(client, tokens.refresh_token) is None


@pytest.mark.asyncio
async def test_a_refresh_token_is_bound_to_its_client_after_a_restart():
    store = _DictStore()
    before = GovernanceOAuthProvider(store=store)
    client = _dcr_client()
    await before.register_client(client)
    tokens = await _sign_in(before, client)

    after = GovernanceOAuthProvider(store=store)
    other = _dcr_client("dcr-2")
    assert await after.load_refresh_token(other, tokens.refresh_token) is None


@pytest.mark.asyncio
async def test_the_static_client_is_not_written_to_the_store():
    """It comes from the environment on every start; persisting it would let a
    stale secret outlive a rotation."""
    store = _DictStore()
    static = build_static_client("google", "s3cret", ["https://example.org/cb"])
    provider = GovernanceOAuthProvider(store=store, static_clients=[static])
    tokens = await _sign_in_static(provider, static)
    assert "client:google" not in store.data
    assert await GovernanceOAuthProvider(store=store, static_clients=[static]).load_access_token(
        tokens.access_token
    ) is not None


async def _sign_in_static(provider, client):
    code_url = await provider.authorize(
        client,
        AuthorizationParams(
            state=None,
            scopes=["mcp:tools"],
            code_challenge="c",
            redirect_uri="https://example.org/cb",
            redirect_uri_provided_explicitly=True,
        ),
    )
    code = code_url.split("code=")[1].split("&")[0]
    return await provider.exchange_authorization_code(
        client, await provider.load_authorization_code(client, code)
    )


@pytest.mark.asyncio
async def test_without_a_store_behaviour_is_memory_only():
    provider = GovernanceOAuthProvider()
    client = _dcr_client()
    await provider.register_client(client)
    tokens = await _sign_in(provider, client)
    assert await provider.load_access_token(tokens.access_token) is not None
    assert await GovernanceOAuthProvider().load_access_token(tokens.access_token) is None


# --------------------------------------------------------------------------- #
# RedisOAuthStore fails soft and never touches live Redis here
# --------------------------------------------------------------------------- #


class _FakeRedis:
    def __init__(self, fail=False):
        self.fail = fail
        self.data = {}
        self.ex = {}

    async def get(self, key):
        if self.fail:
            raise ConnectionError("down")
        return self.data.get(key)

    async def set(self, key, value, ex=None):
        if self.fail:
            raise ConnectionError("down")
        self.data[key] = value
        self.ex[key] = ex

    async def delete(self, *keys):
        if self.fail:
            raise ConnectionError("down")
        for k in keys:
            self.data.pop(k, None)


def _patch_redis(monkeypatch, client):
    async def _get_redis():
        return client

    monkeypatch.setattr("src.cache.redis_client.get_redis", _get_redis)


@pytest.mark.asyncio
async def test_redis_store_prefixes_keys_and_sets_ttls(monkeypatch):
    fake = _FakeRedis()
    _patch_redis(monkeypatch, fake)
    store = RedisOAuthStore()
    await store.set("at:abc", "v", 60)
    assert fake.data == {"unitares:oauth:at:abc": "v"}
    assert fake.ex == {"unitares:oauth:at:abc": 60}
    assert await store.get("at:abc") == "v"
    await store.delete("at:abc")
    assert fake.data == {}


@pytest.mark.asyncio
async def test_redis_store_skips_non_positive_ttls(monkeypatch):
    fake = _FakeRedis()
    _patch_redis(monkeypatch, fake)
    await RedisOAuthStore().set("at:abc", "v", 0)
    assert fake.data == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("client", [None, _FakeRedis(fail=True)])
async def test_redis_store_fails_soft(monkeypatch, client):
    """Redis down or disabled: a miss, never an error, so the provider keeps
    working from memory."""
    _patch_redis(monkeypatch, client)
    store = RedisOAuthStore()
    assert await store.get("at:abc") is None
    await store.set("at:abc", "v", 60)
    await store.delete("at:abc")

    provider = GovernanceOAuthProvider(store=store)
    c = _dcr_client()
    await provider.register_client(c)
    tokens = await _sign_in(provider, c)
    assert await provider.load_access_token(tokens.access_token) is not None


@pytest.mark.asyncio
async def test_redis_store_is_bounded_when_redis_hangs(monkeypatch):
    """A hung Redis must not hang the token endpoint or every /mcp request."""
    import asyncio

    class _Hangs(_FakeRedis):
        async def get(self, key):
            await asyncio.sleep(10)

    _patch_redis(monkeypatch, _Hangs())
    started = time.monotonic()
    assert await RedisOAuthStore(timeout=0.05).get("at:abc") is None
    assert time.monotonic() - started < 1


@pytest.mark.asyncio
async def test_registration_alone_writes_nothing_to_the_store():
    """Unauthenticated POST /register must not grow Redis, the session store."""
    store = _DictStore()
    provider = GovernanceOAuthProvider(store=store)
    for i in range(50):
        await provider.register_client(_dcr_client(f"spam-{i}"))
    assert store.data == {}


@pytest.mark.asyncio
async def test_a_client_is_persisted_once_it_gets_a_token():
    store = _DictStore()
    provider = GovernanceOAuthProvider(store=store)
    client = _dcr_client()
    await provider.register_client(client)
    await _sign_in(provider, client)
    assert f"client:{client.client_id}" in store.data


class _BrokenStore(_DictStore):
    async def set(self, key, value, ttl):
        return False

    async def delete(self, *keys):
        return False


@pytest.mark.asyncio
async def test_a_revocation_that_misses_the_store_is_logged(caplog):
    """Swallowing it would silently undo the revocation once the store is back."""
    import logging

    provider = GovernanceOAuthProvider(store=_BrokenStore())
    client = _dcr_client()
    await provider.register_client(client)
    tokens = await _sign_in(provider, client)
    access = await provider.load_access_token(tokens.access_token)
    with caplog.at_level(logging.ERROR, logger="src.oauth_provider"):
        await provider.revoke_token(access)
    assert any("did NOT reach the store" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    "raw,expected",
    [(None, False), ("true", True), ("1", True), ("false", False), ("0", False), ("nope", False)],
)
def test_dynamic_registration_switch(monkeypatch, raw, expected):
    from src.mcp_listen_config import oauth_dynamic_registration_enabled

    if raw is None:
        monkeypatch.delenv("UNITARES_OAUTH_DYNAMIC_REGISTRATION", raising=False)
    else:
        monkeypatch.setenv("UNITARES_OAUTH_DYNAMIC_REGISTRATION", raw)
    assert oauth_dynamic_registration_enabled() is expected


def test_with_registration_closed_there_is_no_register_route():
    from mcp.server.auth.routes import create_auth_routes
    from mcp.server.auth.settings import ClientRegistrationOptions
    from pydantic import AnyHttpUrl
    from starlette.applications import Starlette
    from starlette.testclient import TestClient

    provider = GovernanceOAuthProvider(
        static_clients=[build_static_client("google", "s3cret", ["https://example.org/cb"])]
    )
    app = Starlette(routes=create_auth_routes(
        provider,
        issuer_url=AnyHttpUrl("https://gov.example.org"),
        client_registration_options=ClientRegistrationOptions(enabled=False),
    ))
    client = TestClient(app)
    resp = client.post("/register", json={"redirect_uris": ["https://x.example/cb"]})
    assert resp.status_code in (404, 405)
    meta = client.get("/.well-known/oauth-authorization-server").json()
    assert "registration_endpoint" not in meta


# --------------------------------------------------------------------------- #
# Refresh over HTTP, through the SDK's own token handler
# --------------------------------------------------------------------------- #


def _http_app(provider):
    from mcp.server.auth.routes import create_auth_routes
    from mcp.server.auth.settings import ClientRegistrationOptions
    from pydantic import AnyHttpUrl
    from starlette.applications import Starlette

    return Starlette(routes=create_auth_routes(
        provider,
        issuer_url=AnyHttpUrl("https://gov.example.org"),
        client_registration_options=ClientRegistrationOptions(enabled=False),
    ))


def _http_sign_in(client_http, client_id, secret, redirect):
    import base64
    import hashlib
    from urllib.parse import parse_qs, urlparse

    verifier = "v" * 64
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    resp = client_http.get(
        "/authorize",
        params={
            "response_type": "code", "client_id": client_id, "redirect_uri": redirect,
            "code_challenge": challenge, "code_challenge_method": "S256", "state": "s",
        },
        follow_redirects=False,
    )
    code = parse_qs(urlparse(resp.headers["location"]).query)["code"][0]
    resp = client_http.post("/token", data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": redirect,
        "code_verifier": verifier, "client_id": client_id, "client_secret": secret,
    })
    assert resp.status_code == 200, resp.text
    return resp.json()


def _http_refresh(client_http, client_id, secret, refresh_token):
    return client_http.post("/token", data={
        "grant_type": "refresh_token", "refresh_token": refresh_token,
        "client_id": client_id, "client_secret": secret,
    })


def test_refresh_grant_works_over_http():
    """The SDK handler reads refresh_token.expires_at; without it every
    refresh was a 500 and connectors were signed out hourly."""
    from starlette.testclient import TestClient

    redirect = "https://example.org/cb"
    static = build_static_client("google", "s3cret", [redirect])
    http = TestClient(_http_app(GovernanceOAuthProvider(static_clients=[static])))
    tokens = _http_sign_in(http, "google", "s3cret", redirect)
    resp = _http_refresh(http, "google", "s3cret", tokens["refresh_token"])
    assert resp.status_code == 200, resp.text
    assert resp.json()["access_token"] != tokens["access_token"]
    # single use
    assert _http_refresh(http, "google", "s3cret", tokens["refresh_token"]).status_code == 400


def test_refresh_grant_works_over_http_after_a_restart():
    from starlette.testclient import TestClient

    redirect = "https://example.org/cb"
    static = build_static_client("google", "s3cret", [redirect])
    store = _DictStore()
    before = TestClient(_http_app(GovernanceOAuthProvider(static_clients=[static], store=store)))
    tokens = _http_sign_in(before, "google", "s3cret", redirect)

    after = TestClient(_http_app(GovernanceOAuthProvider(static_clients=[static], store=store)))
    resp = _http_refresh(after, "google", "s3cret", tokens["refresh_token"])
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_an_expired_persisted_refresh_token_is_refused():
    store = _DictStore()
    before = GovernanceOAuthProvider(store=store, refresh_token_ttl=604800)
    client = _dcr_client()
    await before.register_client(client)
    tokens = await _sign_in(before, client)
    key = next(k for k in store.data if k.startswith("rt:"))
    data = json.loads(store.data[key])
    data["created_at"] = time.time() - 604801
    store.data[key] = json.dumps(data)

    after = GovernanceOAuthProvider(store=store, refresh_token_ttl=604800)
    assert await after.load_refresh_token(client, tokens.refresh_token) is None


@pytest.mark.asyncio
async def test_concurrent_refreshes_with_one_token_mint_one_pair():
    """load_refresh_token awaits the store, so both requests can pass it;
    only one may exchange."""
    import asyncio

    from mcp.server.auth.provider import TokenError

    store = _DictStore()
    provider = GovernanceOAuthProvider(store=store)
    client = _dcr_client()
    await provider.register_client(client)
    tokens = await _sign_in(provider, client)

    first = await provider.load_refresh_token(client, tokens.refresh_token)
    second = await provider.load_refresh_token(client, tokens.refresh_token)
    assert first is not None and second is not None

    results = await asyncio.gather(
        provider.exchange_refresh_token(client, first, []),
        provider.exchange_refresh_token(client, second, []),
        return_exceptions=True,
    )
    ok = [r for r in results if not isinstance(r, Exception)]
    refused = [r for r in results if isinstance(r, TokenError)]
    assert len(ok) == 1 and len(refused) == 1
    assert refused[0].error == "invalid_grant"


class _SlowDeleteStore(_DictStore):
    """A store whose delete yields, as Redis does, so the gap between the
    in-memory claim and the store delete is real."""

    async def delete(self, *keys):
        import asyncio

        await asyncio.sleep(0.01)
        return await super().delete(*keys)


@pytest.mark.asyncio
async def test_a_refresh_arriving_during_the_store_delete_is_refused():
    import asyncio

    from mcp.server.auth.provider import TokenError

    store = _SlowDeleteStore()
    provider = GovernanceOAuthProvider(store=store)
    client = _dcr_client()
    await provider.register_client(client)
    tokens = await _sign_in(provider, client)

    async def refresh(delay):
        await asyncio.sleep(delay)
        entry = await provider.load_refresh_token(client, tokens.refresh_token)
        if entry is None:
            return "refused"
        try:
            await provider.exchange_refresh_token(client, entry, [])
            return "minted"
        except TokenError:
            return "refused"

    results = await asyncio.gather(refresh(0), refresh(0.005))
    assert sorted(results) == ["minted", "refused"]


class _FailingDeleteStore(_DictStore):
    async def delete(self, *keys):
        return False


@pytest.mark.asyncio
async def test_a_used_refresh_token_stays_refused_when_the_store_delete_fails(caplog):
    import logging

    store = _FailingDeleteStore()
    provider = GovernanceOAuthProvider(store=store)
    client = _dcr_client()
    await provider.register_client(client)
    tokens = await _sign_in(provider, client)
    entry = await provider.load_refresh_token(client, tokens.refresh_token)
    with caplog.at_level(logging.ERROR, logger="src.oauth_provider"):
        await provider.exchange_refresh_token(client, entry, [])
    assert any("could NOT be deleted" in r.getMessage() for r in caplog.records)
    assert await provider.load_refresh_token(client, tokens.refresh_token) is None


async def _rotate(provider, client, refresh_token, times):
    for _ in range(times):
        entry = await provider.load_refresh_token(client, refresh_token)
        refresh_token = (await provider.exchange_refresh_token(client, entry, [])).refresh_token
    return refresh_token


@pytest.mark.asyncio
async def test_a_dropped_refresh_digest_whose_delete_landed_stays_refused():
    store = _DictStore()
    provider = GovernanceOAuthProvider(store=store, max_consumed_refresh_per_client=2)
    client = _dcr_client()
    await provider.register_client(client)
    tokens = await _sign_in(provider, client)

    latest = await _rotate(provider, client, tokens.refresh_token, 10)

    assert len(provider._consumed_refresh) <= 2
    assert await provider.load_refresh_token(client, tokens.refresh_token) is None
    restarted = GovernanceOAuthProvider(store=store)
    assert await restarted.load_refresh_token(client, tokens.refresh_token) is None
    assert await provider.load_refresh_token(client, latest) is not None


class _SlowGetStore(_DictStore):
    async def get(self, key):
        import asyncio

        value = await super().get(key)
        await asyncio.sleep(0.01)
        return value


@pytest.mark.asyncio
async def test_a_load_overlapping_an_exchange_does_not_recache_the_used_token():
    import asyncio

    store = _SlowGetStore()
    provider = GovernanceOAuthProvider(store=store)
    client = _dcr_client()
    await provider.register_client(client)
    tokens = await _sign_in(provider, client)
    entry = await provider.load_refresh_token(client, tokens.refresh_token)
    provider._refresh_tokens.clear()  # as after a restart: the load hits the store

    async def slow_load():
        return await provider.load_refresh_token(client, tokens.refresh_token)

    loading = asyncio.create_task(slow_load())
    await asyncio.sleep(0)
    await provider.exchange_refresh_token(client, entry, [])

    assert await loading is None
    assert tokens.refresh_token not in provider._refresh_tokens


@pytest.mark.asyncio
async def test_refresh_digests_whose_delete_failed_are_kept_and_cap_refreshes():
    from mcp.server.auth.provider import TokenError

    store = _FailingDeleteStore()
    provider = GovernanceOAuthProvider(store=store, max_consumed_refresh_per_client=2)
    client = _dcr_client()
    await provider.register_client(client)
    tokens = await _sign_in(provider, client)
    latest = await _rotate(provider, client, tokens.refresh_token, 2)

    entry = await provider.load_refresh_token(client, latest)
    with pytest.raises(TokenError) as refused:
        await provider.exchange_refresh_token(client, entry, [])

    assert refused.value.error == "invalid_request"
    assert len(provider._consumed_refresh) == 2
    # Both still-persisted used tokens stay refused by this process.
    assert await provider.load_refresh_token(client, tokens.refresh_token) is None
    # The refused grant consumed nothing: the token it carried still works.
    assert await provider.load_refresh_token(client, latest) is not None


@pytest.mark.asyncio
async def test_token_caches_have_a_global_cap_and_reload_from_the_store():
    store = _DictStore()
    provider = GovernanceOAuthProvider(
        store=store, max_access_tokens_total=2, max_refresh_tokens_total=2
    )
    issued = []
    for index in range(5):
        client = _dcr_client(f"dcr-{index}")
        await provider.register_client(client)
        issued.append((client, await _sign_in(provider, client)))

    assert len(provider._access_tokens) <= 2
    assert len(provider._refresh_tokens) <= 2
    first_client, first = issued[0]
    assert await provider.load_access_token(first.access_token) is not None
    assert await provider.load_refresh_token(first_client, first.refresh_token) is not None
    assert len(provider._access_tokens) <= 2
    assert len(provider._refresh_tokens) <= 2


@pytest.mark.asyncio
async def test_memory_only_token_caches_have_no_global_eviction():
    """Without a store an evicted token cannot reload, so a global cap would
    revoke another client's live token."""
    provider = GovernanceOAuthProvider(max_access_tokens_total=2, max_refresh_tokens_total=2)
    issued = []
    for index in range(4):
        client = _dcr_client(f"dcr-{index}")
        await provider.register_client(client)
        issued.append((client, await _sign_in(provider, client)))

    first_client, first = issued[0]
    assert await provider.load_access_token(first.access_token) is not None
    assert await provider.load_refresh_token(first_client, first.refresh_token) is not None


class _DeadStore(_DictStore):
    """A store object whose backend is down: every call fails softly."""

    async def get(self, key):
        return None

    async def set(self, key, value, ttl):
        return False

    async def delete(self, *keys):
        return False


@pytest.mark.asyncio
async def test_dynamic_churn_does_not_evict_a_static_clients_cached_tokens():
    static = build_static_client("google", "s3cret", ["https://example.org/cb"])
    provider = GovernanceOAuthProvider(
        store=_DeadStore(),
        static_clients=[static],
        max_access_tokens_total=2,
        max_refresh_tokens_total=2,
    )
    static_tokens = await _sign_in_static(provider, static)
    for index in range(4):
        client = _dcr_client(f"dcr-{index}")
        await provider.register_client(client)
        await _sign_in(provider, client)

    dynamic_cached = [t for t in provider._access_tokens.values() if t.client_id != "google"]
    assert len(dynamic_cached) <= 2
    assert await provider.load_access_token(static_tokens.access_token) is not None
    assert await provider.load_refresh_token(static, static_tokens.refresh_token) is not None


@pytest.mark.asyncio
async def test_client_eviction_frees_token_slots_before_new_tokens_are_cached():
    """Admitting a client past the client cap evicts the oldest registration
    and its cached tokens. The new tokens are cached after that, so they take
    the freed slots instead of evicting a third client's live tokens (which a
    failing store cannot reload)."""
    provider = GovernanceOAuthProvider(
        store=_DeadStore(),
        max_dynamic_clients=2,
        max_access_tokens_total=2,
        max_refresh_tokens_total=2,
    )
    kept, evicted = _dcr_client("dcr-kept"), _dcr_client("dcr-evicted")
    kept_tokens = await _sign_in(provider, kept)
    evicted_tokens = await _sign_in(provider, evicted)
    # The kept client holds the oldest tokens, but the evicted client holds
    # the registration due to leave first.
    provider._access_tokens[kept_tokens.access_token].expires_at -= 10
    provider._refresh_tokens[kept_tokens.refresh_token].created_at -= 10
    provider._dynamic_client_expires_at["dcr-evicted"] = time.time() + 60

    newcomer = _dcr_client("dcr-new")
    new_tokens = await _sign_in(provider, newcomer)

    assert "dcr-evicted" not in provider._clients
    assert await provider.load_access_token(evicted_tokens.access_token) is None
    assert await provider.load_access_token(kept_tokens.access_token) is not None
    assert await provider.load_refresh_token(kept, kept_tokens.refresh_token) is not None
    assert await provider.load_access_token(new_tokens.access_token) is not None
    assert await provider.load_refresh_token(newcomer, new_tokens.refresh_token) is not None


@pytest.mark.asyncio
async def test_dynamic_refresh_churn_does_not_block_a_static_clients_refresh():
    from mcp.server.auth.provider import TokenError

    static = build_static_client("google", "s3cret", ["https://example.org/cb"])
    provider = GovernanceOAuthProvider(
        store=_FailingDeleteStore(),
        static_clients=[static],
        max_consumed_refresh_per_client=4,
        max_consumed_refresh=8,
    )
    static_tokens = await _sign_in_static(provider, static)
    for index in range(2):
        client = _dcr_client(f"dcr-{index}")
        await provider.register_client(client)
        await _rotate(provider, client, (await _sign_in(provider, client)).refresh_token, 4)

    # The global record is full of undeleted dynamic digests: another dynamic
    # client is refused, but the static connector still refreshes.
    third = _dcr_client("dcr-2")
    await provider.register_client(third)
    third_tokens = await _sign_in(provider, third)
    entry = await provider.load_refresh_token(third, third_tokens.refresh_token)
    with pytest.raises(TokenError) as refused:
        await provider.exchange_refresh_token(third, entry, [])
    assert refused.value.error == "invalid_request"

    entry = await provider.load_refresh_token(static, static_tokens.refresh_token)
    rotated = await provider.exchange_refresh_token(static, entry, [])
    assert rotated.refresh_token.startswith("rt_")


@pytest.mark.asyncio
async def test_a_digest_with_a_load_in_flight_is_not_evicted():
    """A load that read the token from the store before its delete landed
    must still find the digest when it resumes, whatever churn happened."""
    import asyncio

    class _GatedGetStore(_DictStore):
        """Holds a read of one key, after reading it, until released."""

        def __init__(self):
            super().__init__()
            self.gated_key = None
            self.release = asyncio.Event()

        async def get(self, key):
            value = await super().get(key)
            if key == self.gated_key:
                await self.release.wait()
            return value

    store = _GatedGetStore()
    provider = GovernanceOAuthProvider(store=store, max_consumed_refresh_per_client=2)
    client = _dcr_client()
    await provider.register_client(client)
    tokens = await _sign_in(provider, client)
    entry = await provider.load_refresh_token(client, tokens.refresh_token)
    provider._refresh_tokens.clear()  # as after a restart: the load hits the store
    store.gated_key = f"rt:{_digest(tokens.refresh_token)}"

    loading = asyncio.create_task(provider.load_refresh_token(client, tokens.refresh_token))
    await asyncio.sleep(0)
    rotated = await provider.exchange_refresh_token(client, entry, [])
    # Two more rotations reach the per-client cap and evict a delete-landed
    # digest; the in-flight one must not be the one evicted.
    await _rotate(provider, client, rotated.refresh_token, 2)
    store.release.set()

    assert await loading is None
    assert provider._refresh_loads_in_flight == {}


class _CountingStore(_DictStore):
    def __init__(self):
        super().__init__()
        self.gets = 0

    async def get(self, key):
        self.gets += 1
        return await super().get(key)


@pytest.mark.asyncio
@pytest.mark.parametrize("token", ["0123abcd" * 8, "some-rest-api-token", "Bearer-ish"])
async def test_non_oauth_bearers_never_touch_the_store(token):
    """Static allowlist and REST tokens reach load_access_token on every
    request; a store lookup for them can only miss, and costs Redis round
    trips (seconds if it hangs)."""
    store = _CountingStore()
    provider = GovernanceOAuthProvider(store=store)
    assert await provider.load_access_token(token) is None
    assert await provider.load_refresh_token(_dcr_client(), token) is None
    assert store.gets == 0


# --------------------------------------------------------------------------- #
# PostgresOAuthStore: durable core.oauth_state backing + fail-soft contract
# --------------------------------------------------------------------------- #


class _FakeOAuthPG:
    def __init__(self, fail_exc: Exception | None = None):
        self.fail_exc = fail_exc
        self.rows: dict[str, tuple[str, float]] = {}  # key -> (value, expires_mono)
        self.ttls: dict[str, int] = {}
        self.acquire_timeouts: list[float | None] = []
        self.query_timeouts: list[float | None] = []
        self.gets = 0

    def acquire(self, *, timeout=None):
        self.acquire_timeouts.append(timeout)
        outer = self

        class _Ctx:
            async def __aenter__(self):
                if outer.fail_exc is not None:
                    raise outer.fail_exc
                return outer

            async def __aexit__(self, *exc):
                return False

        return _Ctx()

    async def fetchval(self, sql: str, key: str, *, timeout=None):
        assert "core.oauth_state" in sql
        assert "expires_at > now()" in sql
        self.query_timeouts.append(timeout)
        self.gets += 1
        entry = self.rows.get(key)
        if entry is None:
            return None
        val, expires_mono = entry
        if expires_mono <= time.monotonic():
            return None
        return val

    async def fetch(self, sql: str, *args, timeout=None):
        assert "core.oauth_state" in sql
        assert "RETURNING key" in sql
        self.query_timeouts.append(timeout)
        now = time.monotonic()
        sql_upper = sql.lstrip().upper()
        if sql_upper.startswith("WITH PRIOR") or sql_upper.startswith("INSERT"):
            keys, tombstone, ttl_seconds = args[0], args[1], int(args[2])
            out = []
            for k in keys:
                entry = self.rows.get(k)
                existed_live = (
                    entry is not None and entry[1] > now and entry[0] != tombstone
                )
                new_exp = max(entry[1], now + ttl_seconds) if entry is not None else now + ttl_seconds
                self.rows[k] = (tombstone, new_exp)
                out.append({"key": k, "existed_live": existed_live})
            return out
        deleted = []
        for k in args[0]:
            if k in self.rows:
                self.rows.pop(k, None)
                deleted.append({"key": k})
        return deleted

    async def execute(self, sql: str, *args, timeout=None):
        assert "core.oauth_state" in sql
        self.query_timeouts.append(timeout)
        key, value, ttl = args
        self.rows[key] = (value, time.monotonic() + ttl)
        self.ttls[key] = ttl
        return "INSERT 0 1"


@pytest.mark.asyncio
async def test_postgres_store_get_set_delete_and_expiry(monkeypatch):
    fake = _FakeOAuthPG()
    monkeypatch.setattr("src.db.get_db", lambda: fake)
    store = PostgresOAuthStore(timeout=1.5)

    assert await store.set("at:abc", "v1", 60) is True
    assert fake.ttls == {"at:abc": 60}
    assert await store.get("at:abc") == "v1"
    # Upsert replaces value and TTL.
    assert await store.set("at:abc", "v2", 120) is True
    assert await store.get("at:abc") == "v2"
    assert fake.ttls["at:abc"] == 120

    # Expired row is filtered out by expires_at > now().
    fake.rows["at:abc"] = ("v2", time.monotonic() - 1.0)
    assert await store.get("at:abc") is None

    # Non-positive TTL skips writing and returns True; empty delete returns True.
    assert await store.set("at:zero", "v", 0) is True
    assert "at:zero" not in fake.rows
    assert await store.delete() is True

    # Delete removes multiple keys.
    assert await store.set("at:k1", "1", 60) is True
    assert await store.set("at:k2", "2", 60) is True
    assert await store.delete("at:k1", "at:k2") is True
    assert await store.get("at:k1") is None
    assert await store.get("at:k2") is None

    assert all(t == 1.5 for t in fake.acquire_timeouts)
    assert all(t == 1.5 for t in fake.query_timeouts)


@pytest.mark.asyncio
async def test_postgres_store_has_no_negative_lookup_or_l1_cache(monkeypatch):
    fake = _FakeOAuthPG()
    monkeypatch.setattr("src.db.get_db", lambda: fake)
    store = PostgresOAuthStore()

    assert await store.get("at:missing") is None
    assert await store.get("at:missing") is None
    assert fake.gets == 2

    # Out-of-band insert is immediately visible (no negative cache).
    fake.rows["at:missing"] = ("fresh", time.monotonic() + 60)
    assert await store.get("at:missing") == "fresh"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "db",
    [None, _FakeOAuthPG(ConnectionError("pg down")), _FakeOAuthPG(TimeoutError("deadline"))],
    ids=["none", "connection-error", "timeout"],
)
async def test_postgres_store_fails_soft(monkeypatch, caplog, db):
    import logging

    monkeypatch.setattr("src.db.get_db", lambda: db)
    store = PostgresOAuthStore(timeout=0.05)

    with caplog.at_level(logging.WARNING, logger="src.oauth_provider"):
        assert await store.get("at:secret_digest_key") is None
        assert await store.set("at:secret_digest_key", "secret-payload", 60) is False
        assert await store.delete("at:secret_digest_key") is False

    # Logs must never leak keys or payloads.
    assert "secret_digest_key" not in caplog.text
    assert "secret-payload" not in caplog.text

    # Provider degrades cleanly to memory-only.
    provider = GovernanceOAuthProvider(store=store)
    client = _dcr_client()
    await provider.register_client(client)
    tokens = await _sign_in(provider, client)
    assert await provider.load_access_token(tokens.access_token) is not None


@pytest.mark.asyncio
async def test_provider_survives_restart_with_postgres_store(monkeypatch):
    fake = _FakeOAuthPG()
    monkeypatch.setattr("src.db.get_db", lambda: fake)
    store = PostgresOAuthStore()

    before = GovernanceOAuthProvider(store=store)
    client = _dcr_client("pg-dcr-1")
    await before.register_client(client)
    tokens = await _sign_in(before, client)

    # Raw tokens are never written; only SHA-256 digest keys exist.
    stored_blob = json.dumps({k: v[0] for k, v in fake.rows.items()})
    assert tokens.access_token not in stored_blob
    assert tokens.refresh_token not in stored_blob
    assert f"at:{_digest(tokens.access_token)}" in fake.rows
    assert f"rt:{_digest(tokens.refresh_token)}" in fake.rows
    assert "client:pg-dcr-1" in fake.rows

    after = GovernanceOAuthProvider(store=store)
    assert await after.get_client("pg-dcr-1") is not None
    access = await after.load_access_token(tokens.access_token)
    assert access is not None and access.client_id == "pg-dcr-1"
    rt = await after.load_refresh_token(client, tokens.refresh_token)
    assert rt is not None
    rotated = await after.exchange_refresh_token(client, rt, [])
    assert f"rt:{_digest(tokens.refresh_token)}" not in fake.rows
    assert f"rt:{_digest(rotated.refresh_token)}" in fake.rows


@pytest.mark.asyncio
async def test_postgres_store_reads_through_legacy_redis_without_backfill(monkeypatch):
    """Pure read-through: PG miss reads from legacy Redis without writing back to PG."""
    fake_pg = _FakeOAuthPG()
    fake_redis = _FakeRedis()
    monkeypatch.setattr("src.db.get_db", lambda: fake_pg)
    _patch_redis(monkeypatch, fake_redis)

    legacy = RedisOAuthStore()
    await legacy.set("at:tok1", "legacy-token", 1200)
    await legacy.set("client:c1", "legacy-client", 5000)

    store = PostgresOAuthStore(fallback_redis=legacy)
    assert await store.get("at:tok1") == "legacy-token"
    assert await store.get("client:c1") == "legacy-client"
    # No write-on-read backfill into PostgreSQL.
    assert "at:tok1" not in fake_pg.rows
    assert "client:c1" not in fake_pg.rows

    # Writing through set() persists in PG and clears the legacy Redis copy.
    assert await store.set("at:tok1", "fresh-pg", 1200) is True
    assert fake_pg.rows["at:tok1"][0] == "fresh-pg"
    assert "unitares:oauth:at:tok1" not in fake_redis.data
    assert await store.get("at:tok1") == "fresh-pg"


@pytest.mark.asyncio
async def test_postgres_store_concurrent_get_and_delete_cannot_recreate_row(monkeypatch):
    """Codex #2 / Claude #3: an in-flight get() reading legacy Redis while
    delete() runs must never recreate the deleted key in PostgreSQL."""
    import asyncio

    fake_pg = _FakeOAuthPG()
    fake_redis = _FakeRedis()
    monkeypatch.setattr("src.db.get_db", lambda: fake_pg)
    _patch_redis(monkeypatch, fake_redis)

    legacy = RedisOAuthStore()
    await legacy.set("rt:raced", "legacy-rt", 3600)

    read_entered = asyncio.Event()
    release_read = asyncio.Event()

    class _GatedFallback(OAuthStateStore):
        async def get(self, key):
            val = await legacy.get(key)
            read_entered.set()
            await release_read.wait()
            return val

        async def set(self, key, value, ttl):
            return await legacy.set(key, value, ttl)

        async def delete(self, *keys):
            return await legacy.delete(*keys)

    store = PostgresOAuthStore(fallback_redis=_GatedFallback())
    get_task = asyncio.create_task(store.get("rt:raced"))
    await read_entered.wait()

    # Delete lands while get() is suspended after reading legacy Redis.
    assert await store.delete("rt:raced") is True
    release_read.set()
    await get_task

    # PG must remain empty and subsequent get() must return None.
    assert "rt:raced" not in fake_pg.rows
    assert "unitares:oauth:rt:raced" not in fake_redis.data
    assert await store.get("rt:raced") is None


@pytest.mark.asyncio
async def test_postgres_store_delete_removes_both_pg_and_legacy_redis(monkeypatch):
    """Revoked tokens and consumed refresh tokens must not resurrect from legacy Redis."""
    fake_pg = _FakeOAuthPG()
    fake_redis = _FakeRedis()
    monkeypatch.setattr("src.db.get_db", lambda: fake_pg)
    _patch_redis(monkeypatch, fake_redis)

    legacy = RedisOAuthStore()
    await legacy.set("rt:revoked", "old-refresh", 3600)

    store = PostgresOAuthStore(fallback_redis=legacy)
    assert await store.get("rt:revoked") == "old-refresh"
    assert "unitares:oauth:rt:revoked" in fake_redis.data

    # Delete removes from both PG and legacy Redis so a subsequent read cannot resurrect it.
    assert await store.delete("rt:revoked") is True
    assert "rt:revoked" not in fake_pg.rows
    assert "unitares:oauth:rt:revoked" not in fake_redis.data
    assert await store.get("rt:revoked") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("redis_client", [None, _FakeRedis(fail=True)], ids=["absent", "failing"])
async def test_postgres_store_degrades_cleanly_when_fallback_redis_unavailable(
    monkeypatch, redis_client
):
    """Post-cutover keys owned by PostgreSQL delete cleanly (True) even during a
    Redis outage; keys missing from PostgreSQL (possible pre-cutover Redis-only
    keys) return False when fallback_redis fails so replay guards stay armed."""
    fake_pg = _FakeOAuthPG()
    monkeypatch.setattr("src.db.get_db", lambda: fake_pg)
    _patch_redis(monkeypatch, redis_client)

    store = PostgresOAuthStore(fallback_redis=RedisOAuthStore())
    assert await store.set("at:pgonly", "v1", 60) is True
    assert await store.get("at:pgonly") == "v1"
    assert await store.get("at:miss") is None
    # PG-owned key converted to durable tombstone via UPDATE ... RETURNING key
    # -> returns True despite Redis outage and prevents resurrection.
    from src.oauth_provider import _OAUTH_TOMBSTONE

    assert await store.delete("at:pgonly") is True
    assert fake_pg.rows["at:pgonly"][0] == _OAUTH_TOMBSTONE
    assert await store.get("at:pgonly") is None
    # Key NOT in PG (may live in legacy Redis) -> still writes durable PG
    # tombstone to block restart resurrection, and returns False when Redis fails.
    assert await store.delete("rt:legacy-only") is False
    assert fake_pg.rows["rt:legacy-only"][0] == _OAUTH_TOMBSTONE
    assert await store.get("rt:legacy-only") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["returns_false", "raises"])
async def test_postgres_store_post_cutover_refresh_rotation_succeeds_during_redis_outage(
    monkeypatch, caplog, mode
):
    """Post-cutover tokens exist in PG (RETURNING key matches), so repeated
    refresh rotations succeed without false errors or stalling on caps during a
    Redis outage."""
    import logging

    fake_pg = _FakeOAuthPG()
    monkeypatch.setattr("src.db.get_db", lambda: fake_pg)

    class _FailingFallback(OAuthStateStore):
        async def get(self, key):
            return None

        async def set(self, key, value, ttl):
            return False

        async def delete(self, *keys):
            if mode == "raises":
                raise ConnectionError("redis unreachable")
            return False

    store = PostgresOAuthStore(fallback_redis=_FailingFallback())
    provider = GovernanceOAuthProvider(store=store, max_consumed_refresh_per_client=2)
    client = _dcr_client("pg-post-cutover")
    await provider.register_client(client)
    tokens = await _sign_in(provider, client)

    with caplog.at_level(logging.ERROR, logger="src.oauth_provider"):
        latest = await _rotate(provider, client, tokens.refresh_token, 5)

    assert latest.startswith("rt_")
    assert not any("could NOT be deleted" in r.getMessage() for r in caplog.records)
    assert all(deleted for _, _, deleted in provider._consumed_refresh.values())


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["returns_false", "raises"])
async def test_postgres_store_legacy_redis_delete_failure_keeps_refresh_guard(
    monkeypatch, caplog, mode
):
    """Pre-cutover legacy Redis-only tokens are NOT in PG (RETURNING key is
    empty): if fallback_redis.delete() returns False or raises, delete() returns
    False so exchange_refresh_token keeps store_deleted=False and logs ERROR."""
    import logging

    fake_pg = _FakeOAuthPG()
    monkeypatch.setattr("src.db.get_db", lambda: fake_pg)

    class _LegacyRedisFailsDelete(OAuthStateStore):
        def __init__(self):
            self.data: dict[str, str] = {}

        async def get(self, key):
            return self.data.get(key)

        async def set(self, key, value, ttl):
            self.data[key] = value
            return True

        async def delete(self, *keys):
            if mode == "raises":
                raise ConnectionError("redis unreachable")
            return False

    legacy = _LegacyRedisFailsDelete()
    client = _dcr_client("pg-legacy-guard")
    raw_rt = "rt_legacy_pre_cutover_token"
    digest = _digest(raw_rt)
    legacy.data[f"rt:{digest}"] = json.dumps({
        "client_id": client.client_id,
        "scopes": ["mcp:tools"],
        "created_at": time.time(),
    })

    store = PostgresOAuthStore(fallback_redis=legacy)
    provider = GovernanceOAuthProvider(store=store)
    await provider.register_client(client)

    entry = await provider.load_refresh_token(client, raw_rt)
    assert entry is not None
    assert f"rt:{digest}" not in fake_pg.rows  # pre-cutover: absent from PG
    with caplog.at_level(logging.ERROR, logger="src.oauth_provider"):
        await provider.exchange_refresh_token(client, entry, [])

    assert digest in provider._consumed_refresh
    assert provider._consumed_refresh[digest][2] is False  # store_deleted=False retained
    assert any("could NOT be deleted" in r.getMessage() for r in caplog.records)
    # Round-12 Codex #1: even though the legacy token was Redis-only (absent
    # from PG), delete() persisted a durable PG tombstone so a brand-new
    # PostgresOAuthStore after server restart cannot resurrect it from Redis.
    from src.oauth_provider import _OAUTH_TOMBSTONE

    assert fake_pg.rows[f"rt:{digest}"][0] == _OAUTH_TOMBSTONE
    restarted_store = PostgresOAuthStore(fallback_redis=legacy)
    assert await restarted_store.get(f"rt:{digest}") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "pg_db",
    [None, _FakeOAuthPG(ConnectionError("pg down")), _FakeOAuthPG(TimeoutError("pg timeout"))],
    ids=["none", "connection-error", "timeout"],
)
async def test_postgres_store_get_fails_closed_on_pg_error_without_touching_redis(
    monkeypatch, pg_db
):
    """Codex #1 / Claude #2: on PG error or unavailability, get() must NOT fall
    through to legacy Redis (so revoked legacy tokens cannot bypass an
    unreachable PG revocation marker). On a clean PG miss, it DOES fall through."""
    called = []

    class _SpyFallback(OAuthStateStore):
        async def get(self, key):
            called.append(key)
            return "legacy-value"

        async def set(self, key, value, ttl):
            return True

        async def delete(self, *keys):
            return True

    monkeypatch.setattr("src.db.get_db", lambda: pg_db)
    store = PostgresOAuthStore(fallback_redis=_SpyFallback())
    assert await store.get("rt:secret") is None
    assert called == []

    # Clean PG miss DOES fall through to fallback_redis.
    monkeypatch.setattr("src.db.get_db", lambda: _FakeOAuthPG())
    assert await store.get("rt:secret") == "legacy-value"
    assert called == ["rt:secret"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["returns_false", "raises"])
async def test_postgres_store_set_warns_when_fallback_redis_cleanup_fails(
    monkeypatch, caplog, mode
):
    import logging

    fake_pg = _FakeOAuthPG()
    monkeypatch.setattr("src.db.get_db", lambda: fake_pg)

    class _FailingCleanup(OAuthStateStore):
        async def get(self, key):
            return None

        async def set(self, key, value, ttl):
            return True

        async def delete(self, *keys):
            if mode == "raises":
                raise ConnectionError("redis down")
            return False

    store = PostgresOAuthStore(fallback_redis=_FailingCleanup())
    with caplog.at_level(logging.WARNING, logger="src.oauth_provider"):
        assert await store.set("at:fresh", "val", 60) is True
    assert "fallback Redis cleanup" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["returns_false", "raises"])
async def test_postgres_store_delete_warns_when_fallback_redis_delete_fails(
    monkeypatch, caplog, mode
):
    """Claude [P3] #5: delete() must log a WARNING whenever fallback Redis
    deletion fails, even when the key already existed in PG and delete()
    returns True after persisting a 30-day tombstone."""
    import logging

    fake_pg = _FakeOAuthPG()
    monkeypatch.setattr("src.db.get_db", lambda: fake_pg)

    class _FailingDelete(OAuthStateStore):
        async def get(self, key):
            return None

        async def set(self, key, value, ttl):
            return True

        async def delete(self, *keys):
            if mode == "raises":
                raise ConnectionError("redis down")
            return False

    store = PostgresOAuthStore(fallback_redis=_FailingDelete())
    assert await store.set("rt:existing", '{"ok":true}', 300) is True
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="src.oauth_provider"):
        assert await store.delete("rt:existing") is True
    assert "OAuth fallback Redis delete failed" in caplog.text
    assert "30-day PostgreSQL tombstone" in caplog.text


@pytest.mark.asyncio
async def test_postgres_store_bounds_slow_acquire_across_all_ops(monkeypatch):
    """Codex #2 / Claude #1: slow/hanging db.acquire() is bounded by self._timeout
    on get(), set(), and delete() via outer asyncio.wait_for."""
    import asyncio

    class _HangingAcquireDB:
        def acquire(self, *, timeout=None):
            class _Ctx:
                async def __aenter__(self):
                    await asyncio.sleep(5.0)
                    return self

                async def __aexit__(self, *exc):
                    return False

            return _Ctx()

    monkeypatch.setattr("src.db.get_db", lambda: _HangingAcquireDB())
    store = PostgresOAuthStore(timeout=0.05)

    for coro, expected in (
        (store.get("at:slow"), None),
        (store.set("at:slow", "v", 60), False),
        (store.delete("at:slow"), False),
    ):
        started = time.monotonic()
        assert await coro is expected
        assert time.monotonic() - started < 1.0
