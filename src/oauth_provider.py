"""
OAuth 2.1 Authorization Server Provider for unitares-governance.

Implements the MCP SDK's OAuthAuthorizationServerProvider protocol.
State lives in memory and, when a store is given (PostgreSQL
``core.oauth_state`` in production, with optional legacy Redis read-through), is
written through so issued tokens and DCR registrations survive a restart: a
connector signed in before a restart stays signed in after it. Authorization
codes are short-lived, provider-signed envelopes, so abandoned authorization
requests consume no server-side state. A restart mid-sign-in invalidates them.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import contextvars
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, unquote, urlencode, urlparse

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizeError,
    AuthorizationParams,
    OAuthAuthorizationServerProvider,
    OAuthToken,
    RegistrationError,
    TokenError,
)
from mcp.shared.auth import OAuthClientInformationFull

from src.oauth_connectors import ConnectorRegistryUnavailableError, managed_client_id


@dataclass
class AuthCodeEntry:
    """Stored authorization code with metadata."""
    code: str
    client_id: str
    redirect_uri: str
    code_challenge: str
    scopes: list[str]
    redirect_uri_provided_explicitly: bool = True
    created_at: float = field(default_factory=time.time)
    expires_at: float = 0.0
    resource: str | None = None

    def is_expired(self, ttl: int = 300) -> bool:
        return time.time() > self.created_at + ttl


@dataclass
class RefreshTokenEntry:
    """Stored refresh token with metadata."""
    token: str
    client_id: str
    scopes: list[str]
    created_at: float = field(default_factory=time.time)
    #: Read by the SDK's token handler on every refresh grant; without it the
    #: grant raised AttributeError (HTTP 500) and no connector could refresh.
    expires_at: int | None = None
    resource: str | None = None

    def is_expired(self, ttl: int = 604800) -> bool:
        return time.time() > self.created_at + ttl


logger = logging.getLogger(__name__)

#: A DCR registration is written to the store only when a token is issued
#: to it, then expires unless another token is issued within this window.
#: POST /register alone writes nothing; with registration and auto-approval
#: both open, anyone can still obtain a token (and so a stored client).
CLIENT_STATE_TTL = 30 * 86400
PENDING_CLIENT_TTL = 10 * 60

# Process-local OAuth state stays bounded even when the durable store is
# unavailable. Authorization codes are stateless signed envelopes, and live
# token caches are bounded per client so one client's token churn cannot evict
# another's live tokens. The dynamic-client cache has a separate global cap:
# the durable store can reload an issued client after eviction, while
# memory-only open enrollment may require that client to register again. Evicting a dynamic client also
# drops its cached tokens. With a store, dynamic clients' cached tokens also
# have a global cap (an evicted token reloads from the store on its next
# use). Redeemed codes and used refresh-token digests from dynamic clients
# share global caps too. Static and managed clients are exempt from every
# global cap, so open enrollment cannot lock them out; their per-client caps
# times an operator-controlled number of ids bound them. Used refresh-token
# digests are also capped per client; only digests whose store delete landed
# are evicted.
# Limits are constructor-overridable for constrained deployments and tests.
DEFAULT_MAX_DYNAMIC_CLIENTS = 256
DEFAULT_MAX_AUTH_CODES = 1024
DEFAULT_MAX_AUTH_CODES_PER_CLIENT = 32
DEFAULT_MAX_ACCESS_TOKENS = 256
DEFAULT_MAX_REFRESH_TOKENS = 256
DEFAULT_MAX_ACCESS_TOKENS_TOTAL = 4096
DEFAULT_MAX_REFRESH_TOKENS_TOTAL = 4096
DEFAULT_MAX_CONSUMED_REFRESH_PER_CLIENT = 256
DEFAULT_MAX_CONSUMED_REFRESH = 4096


class OAuthStateStore:
    """Key/value store for OAuth state. Every method must fail soft: a store
    that is down degrades the provider to memory-only, never to an error."""

    async def get(self, key: str) -> str | None:  # pragma: no cover - interface
        raise NotImplementedError

    async def set(self, key: str, value: str, ttl: int) -> bool:  # pragma: no cover
        """Write; True if it landed."""
        raise NotImplementedError

    async def delete(self, *keys: str) -> bool:  # pragma: no cover
        """Delete; True if it landed."""
        raise NotImplementedError


class RedisOAuthStore(OAuthStateStore):
    """OAuth state in Redis, the server's session store, with per-key TTLs.

    Keys hold a SHA-256 of each token, never the token itself. Every call is
    bounded by ``asyncio.wait_for`` (async Redis is not ExecutorPool-wrapped)
    and any failure reads as a miss.
    """

    PREFIX = "unitares:oauth:"

    def __init__(self, timeout: float = 1.0):
        self._timeout = timeout

    async def _redis(self):
        from src.cache.redis_client import get_redis

        return await asyncio.wait_for(get_redis(), timeout=self._timeout)

    async def get(self, key: str) -> str | None:
        try:
            redis = await self._redis()
            if redis is None:
                return None
            return await asyncio.wait_for(redis.get(self.PREFIX + key), timeout=self._timeout)
        except Exception as exc:
            logger.warning("OAuth store read failed (%s); using memory only", type(exc).__name__)
            return None

    async def set(self, key: str, value: str, ttl: int) -> bool:
        if ttl <= 0:
            return True
        try:
            redis = await self._redis()
            if redis is None:
                return False
            await asyncio.wait_for(
                redis.set(self.PREFIX + key, value, ex=int(ttl)), timeout=self._timeout
            )
            return True
        except Exception as exc:
            logger.warning("OAuth store write failed (%s); state is memory-only", type(exc).__name__)
            return False

    async def delete(self, *keys: str) -> bool:
        if not keys:
            return True
        try:
            redis = await self._redis()
            if redis is None:
                return False
            await asyncio.wait_for(
                redis.delete(*(self.PREFIX + k for k in keys)), timeout=self._timeout
            )
            return True
        except Exception as exc:
            logger.warning("OAuth store delete failed (%s)", type(exc).__name__)
            return False


_OAUTH_TOMBSTONE = "__UNITARES_OAUTH_DELETED__"
# 30-day retention window: blocks resurrection via Redis read-through across
# server restarts and transient Redis outages during rolling cutover until
# legacy Redis is retired or pruned via scripts/migration/migrate_redis_to_postgres.py.
# Not indefinite protection if a TTL-less legacy Redis key fails deletion and
# Redis remains attached past 30 days.
_OAUTH_TOMBSTONE_TTL_SECONDS = 30 * 86400


class PostgresOAuthStore(OAuthStateStore):
    """Durable OAuth state in PostgreSQL ``core.oauth_state`` with per-row TTLs.

    Keys keep the provider's existing SHA-256 token digests (never raw tokens).
    Every database operation forwards ``timeout=self._timeout`` to asyncpg AND
    wraps the full acquire+query coroutine (including pool initialization) in
    ``asyncio.wait_for(..., timeout=self._timeout)``; any DB error or timeout
    fails soft to memory-only. No negative-lookup or extra L1 cache lives in
    this store.

    When ``fallback_redis`` is supplied for zero-disruption cutover:
    - ``get()`` is pure read-through on a clean PostgreSQL miss: it checks
      PostgreSQL first and reads from ``fallback_redis`` only when PostgreSQL
      was reachable and returned ``None`` (never on PostgreSQL errors or
      timeouts, so an unreachable PostgreSQL revocation marker cannot be
      bypassed), without writing back to PostgreSQL. An unexpired durable
      delete tombstone (``_OAUTH_TOMBSTONE``) in PostgreSQL returns ``None``
      immediately without consulting ``fallback_redis``.
    - ``set()`` writes to PostgreSQL (overwriting any prior tombstone) and
      best-effort clears any stale legacy Redis copy once the PostgreSQL write
      lands (logging a warning if the legacy cleanup fails).
    - ``delete()`` deletes from ``fallback_redis`` first when configured:
      - If ``fallback_redis.delete()`` succeeds (or ``fallback_redis is None``),
        the rows are physically deleted from PostgreSQL.
      - If ``fallback_redis.delete()`` fails, every requested key is atomically
        upserted as a durable 30-day tombstone (``_OAUTH_TOMBSTONE``) in
        PostgreSQL — including legacy Redis-only keys previously absent from
        PostgreSQL — preventing resurrection via read-through across server
        restarts and transient Redis outages during the 30-day retention window
        (until legacy Redis is retired or pruned via
        ``scripts/migration/migrate_redis_to_postgres.py``; not indefinite
        protection if a TTL-less legacy Redis key fails deletion and Redis
        remains attached past 30 days), and logs a ``WARNING`` so operators see
        any unpruned legacy key. If every requested key was already a live
        non-tombstone PostgreSQL row, ``delete()`` returns ``True`` (so
        post-cutover refresh rotation survives a Redis outage). If any requested
        key was absent from PostgreSQL (a legacy Redis-only key whose Redis
        deletion failed), ``delete()`` still persists the PostgreSQL tombstone
        and returns ``False`` so callers log the legacy Redis failure and keep
        in-process guards armed.
    """

    def __init__(
        self,
        timeout: float = 2.0,
        fallback_redis: OAuthStateStore | None = None,
    ):
        self._timeout = timeout
        self._fallback_redis = fallback_redis

    def _db(self):
        from src.db import get_db

        return get_db()

    async def _run_pg(self, op):
        """Acquire a connection and execute ``op(conn)`` within ``self._timeout``."""
        async def _inner():
            db = self._db()
            if db is None:
                return None, False
            async with db.acquire(timeout=self._timeout) as conn:
                return await op(conn), True

        return await asyncio.wait_for(_inner(), timeout=self._timeout)

    async def _set_pg(self, key: str, value: str, ttl: int) -> bool:
        if ttl <= 0:
            return True
        try:
            _, ran = await self._run_pg(
                lambda conn: conn.execute(
                    "INSERT INTO core.oauth_state (key, value, expires_at, updated_at) "
                    "VALUES ($1, $2, now() + ($3 * INTERVAL '1 second'), now()) "
                    "ON CONFLICT (key) DO UPDATE SET "
                    "value = EXCLUDED.value, "
                    "expires_at = EXCLUDED.expires_at, "
                    "updated_at = now()",
                    key,
                    value,
                    int(ttl),
                    timeout=self._timeout,
                )
            )
            return ran
        except Exception as exc:
            logger.warning("OAuth Postgres store write failed (%s); state is memory-only", type(exc).__name__)
            return False

    async def get(self, key: str) -> str | None:
        pg_ok = False
        try:
            val, ran = await self._run_pg(
                lambda conn: conn.fetchval(
                    "SELECT value FROM core.oauth_state "
                    "WHERE key = $1 AND expires_at > now()",
                    key,
                    timeout=self._timeout,
                )
            )
            pg_ok = ran
            if val is not None:
                if val == _OAUTH_TOMBSTONE:
                    return None
                return val
        except Exception as exc:
            logger.warning("OAuth Postgres store read failed (%s); using memory only", type(exc).__name__)

        if not pg_ok or self._fallback_redis is None:
            return None

        try:
            return await self._fallback_redis.get(key)
        except Exception as exc:
            logger.warning("OAuth fallback Redis read failed (%s)", type(exc).__name__)
            return None

    async def set(self, key: str, value: str, ttl: int) -> bool:
        if ttl <= 0:
            return True
        ok = await self._set_pg(key, value, ttl)
        if ok and self._fallback_redis is not None:
            try:
                if not await self._fallback_redis.delete(key):
                    logger.warning("OAuth fallback Redis cleanup after write returned False")
            except Exception as exc:
                logger.warning("OAuth fallback Redis cleanup after write failed (%s)", type(exc).__name__)
        return ok

    async def delete(self, *keys: str) -> bool:
        if not keys:
            return True
        unique_keys = list(dict.fromkeys(keys))

        if self._fallback_redis is None:
            try:
                _, ran = await self._run_pg(
                    lambda conn: conn.fetch(
                        "DELETE FROM core.oauth_state WHERE key = ANY($1::text[]) RETURNING key",
                        unique_keys,
                        timeout=self._timeout,
                    )
                )
                return bool(ran)
            except Exception as exc:
                logger.warning("OAuth Postgres store delete failed (%s)", type(exc).__name__)
                return False

        redis_ok = False
        redis_err: str | None = None
        try:
            redis_ok = bool(await self._fallback_redis.delete(*unique_keys))
            if not redis_ok:
                redis_err = "returned False"
        except Exception as exc:
            redis_ok = False
            redis_err = type(exc).__name__

        if redis_ok:
            try:
                _, ran = await self._run_pg(
                    lambda conn: conn.fetch(
                        "DELETE FROM core.oauth_state WHERE key = ANY($1::text[]) RETURNING key",
                        unique_keys,
                        timeout=self._timeout,
                    )
                )
                return bool(ran)
            except Exception as exc:
                logger.warning("OAuth Postgres store delete failed (%s)", type(exc).__name__)
                return False

        logger.warning(
            "OAuth fallback Redis delete failed (%s) for %d key(s); persisting 30-day "
            "PostgreSQL tombstone(s) to block resurrection until legacy Redis is pruned or retired",
            redis_err or "unknown",
            len(unique_keys),
        )

        # Legacy Redis delete failed: atomically upsert durable 30-day
        # tombstones in PostgreSQL for ALL requested keys (including legacy
        # Redis-only keys previously absent from PG) so read-through cannot
        # resurrect deleted/consumed tokens during the 30-day retention window
        # (until Redis is retired or pruned via migrate_redis_to_postgres.py).
        # Track which keys were already live non-tombstone PG rows so
        # post-cutover rotations return True while legacy Redis-only delete
        # failures still return False (fail-closed alerting).
        pg_ok = False
        tombstoned: set[str] = set()
        existed_live: set[str] = set()
        try:
            rows, ran = await self._run_pg(
                lambda conn: conn.fetch(
                    "WITH prior AS ("
                    "    SELECT key FROM core.oauth_state "
                    "    WHERE key = ANY($1::text[]) "
                    "      AND expires_at > now() "
                    "      AND value <> $2"
                    "), "
                    "upserted AS ("
                    "    INSERT INTO core.oauth_state (key, value, expires_at, updated_at) "
                    "    SELECT k, $2, now() + ($3 * INTERVAL '1 second'), now() "
                    "    FROM unnest($1::text[]) AS k "
                    "    ON CONFLICT (key) DO UPDATE SET "
                    "        value = EXCLUDED.value, "
                    "        expires_at = GREATEST("
                    "            COALESCE(core.oauth_state.expires_at, now()), "
                    "            EXCLUDED.expires_at"
                    "        ), "
                    "        updated_at = now() "
                    "    RETURNING key"
                    ") "
                    "SELECT u.key, (p.key IS NOT NULL) AS existed_live "
                    "FROM upserted u "
                    "LEFT JOIN prior p ON p.key = u.key",
                    unique_keys,
                    _OAUTH_TOMBSTONE,
                    _OAUTH_TOMBSTONE_TTL_SECONDS,
                    timeout=self._timeout,
                )
            )
            pg_ok = ran
            if ran and rows:
                for r in rows:
                    k = str(r["key"])
                    tombstoned.add(k)
                    if r["existed_live"]:
                        existed_live.add(k)
        except Exception as exc:
            logger.warning("OAuth Postgres store tombstone upsert failed (%s)", type(exc).__name__)
            return False

        if not pg_ok or len(tombstoned) != len(unique_keys):
            return False

        missing_from_pg = [k for k in unique_keys if k not in existed_live]
        if missing_from_pg:
            logger.warning(
                "OAuth fallback Redis delete failed for %d key(s) absent from PostgreSQL; "
                "persisted durable PostgreSQL tombstone(s) to block resurrection",
                len(missing_from_pg),
            )
            return False
        return True


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class GovernanceOAuthProvider(OAuthAuthorizationServerProvider):
    """
    OAuth 2.1 Authorization Server for unitares-governance.

    Implements OAuthAuthorizationServerProvider protocol from the MCP SDK.
    Single-user, personal server — optimized for simplicity. With a ``store``,
    tokens and DCR clients are written through and loaded back on a miss.
    """

    def __init__(
        self,
        secret: str | None = None,
        auto_approve: bool = True,
        access_token_ttl: int = 3600,
        refresh_token_ttl: int = 604800,
        auth_code_ttl: int = 300,
        static_clients: list[OAuthClientInformationFull] | None = None,
        store: OAuthStateStore | None = None,
        connector_registry=None,
        max_dynamic_clients: int = DEFAULT_MAX_DYNAMIC_CLIENTS,
        max_auth_codes: int = DEFAULT_MAX_AUTH_CODES,
        max_auth_codes_per_client: int = DEFAULT_MAX_AUTH_CODES_PER_CLIENT,
        max_access_tokens: int = DEFAULT_MAX_ACCESS_TOKENS,
        max_refresh_tokens: int = DEFAULT_MAX_REFRESH_TOKENS,
        max_access_tokens_total: int = DEFAULT_MAX_ACCESS_TOKENS_TOTAL,
        max_refresh_tokens_total: int = DEFAULT_MAX_REFRESH_TOKENS_TOTAL,
        max_consumed_refresh_per_client: int = DEFAULT_MAX_CONSUMED_REFRESH_PER_CLIENT,
        max_consumed_refresh: int = DEFAULT_MAX_CONSUMED_REFRESH,
        resource_url: str | None = None,
    ):
        self.resource_url = resource_url
        self._secret = secret or secrets.token_hex(32)
        self._auth_code_secret = hmac.new(
            self._secret.encode(), secrets.token_bytes(32), hashlib.sha256
        ).digest()
        self._auto_approve = auto_approve
        self._access_token_ttl = access_token_ttl
        self._refresh_token_ttl = refresh_token_ttl
        self._auth_code_ttl = auth_code_ttl
        self._max_dynamic_clients = max(1, int(max_dynamic_clients))
        # Not clamped to max_auth_codes: that cap counts dynamic clients only,
        # so it must not lower a static or managed client's own cap.
        self._max_auth_codes_per_client = max(1, int(max_auth_codes_per_client))
        self._max_access_tokens_per_client = max(1, int(max_access_tokens))
        self._max_refresh_tokens_per_client = max(1, int(max_refresh_tokens))
        self._max_auth_codes = max(1, int(max_auth_codes))
        self._max_access_tokens = max(1, int(max_access_tokens_total))
        self._max_refresh_tokens = max(1, int(max_refresh_tokens_total))
        self._max_consumed_refresh_per_client = max(1, int(max_consumed_refresh_per_client))
        self._max_consumed_refresh = max(1, int(max_consumed_refresh))

        # Pre-registered clients survive restarts because they come from the
        # environment, not from DCR. Connectors that cannot self-register
        # (Google's custom MCP connector asks for a client ID and secret) need one.
        for c in static_clients or ():
            if c.client_id and managed_client_id(c.client_id):
                logger.error(
                    "[OAUTH] Static OAuth client_id uses the reserved "
                    "unitares_connector_ prefix; rename UNITARES_OAUTH_STATIC_CLIENT_ID"
                )
                raise ValueError(
                    "static OAuth client_id cannot use the reserved unitares_connector_ prefix"
                )
        self._clients: dict[str, OAuthClientInformationFull] = {
            c.client_id: c for c in (static_clients or []) if c.client_id
        }
        self._consumed_auth_codes: dict[str, tuple[str, float]] = {}
        self._access_tokens: dict[str, AccessToken] = {}
        self._refresh_tokens: dict[str, RefreshTokenEntry] = {}
        self._store = store
        self.connector_registry = connector_registry
        self._static_client_ids = frozenset(self._clients)
        self._dynamic_client_expires_at: dict[str, float] = {}
        self._approved_dynamic_client_ids: set[str] = set()
        # Digests of refresh tokens already exchanged, as (client_id, expiry,
        # store_deleted). The store delete is awaited (and can fail), so
        # without this a request arriving meanwhile would reload the used
        # token from the store. Once the delete has landed (or there is no
        # store) the token cannot be reloaded, so its digest may be evicted.
        self._consumed_refresh: dict[str, tuple[str, float, bool]] = {}
        # Digests of refresh tokens with a load in progress, with a count of
        # concurrent loads. Eviction keeps those digests: such a load may have
        # read the token from the store before its delete landed.
        self._refresh_loads_in_flight: dict[str, int] = {}

    def _prune_expired_state(self) -> None:
        """Remove expired process-local entries before accepting new state."""
        now = time.time()
        expired_clients = [
            client_id
            for client_id, expires_at in self._dynamic_client_expires_at.items()
            if expires_at <= now
        ]
        for client_id in expired_clients:
            self._clients.pop(client_id, None)
            self._dynamic_client_expires_at.pop(client_id, None)
            self._approved_dynamic_client_ids.discard(client_id)
        if expired_clients:
            self._drop_cached_tokens(set(expired_clients))
        self._consumed_auth_codes = {
            digest: (client_id, expiry)
            for digest, (client_id, expiry) in self._consumed_auth_codes.items()
            if expiry > now
        }
        self._access_tokens = {
            token: entry
            for token, entry in self._access_tokens.items()
            if not entry.expires_at or entry.expires_at >= int(now)
        }
        self._refresh_tokens = {
            token: entry
            for token, entry in self._refresh_tokens.items()
            if not entry.is_expired(self._refresh_token_ttl)
        }
        self._consumed_refresh = {
            digest: claimed
            for digest, claimed in self._consumed_refresh.items()
            if claimed[1] > now
        }

    def _drop_cached_tokens(self, client_ids: set[str]) -> None:
        """Forget cached tokens of clients no longer held in memory. Tokens
        written to the store stay valid and reload on their next use."""
        self._access_tokens = {
            token: entry for token, entry in self._access_tokens.items()
            if entry.client_id not in client_ids
        }
        self._refresh_tokens = {
            token: entry for token, entry in self._refresh_tokens.items()
            if entry.client_id not in client_ids
        }

    def _is_dynamic_client_id(self, client_id: str) -> bool:
        return client_id not in self._static_client_ids and not managed_client_id(client_id)

    def _evict_deleted_refresh_digest(self, owned_by: Callable[[str], bool]) -> bool:
        """Drop the oldest used-refresh digest whose store delete landed.

        Digests with a load in flight are skipped: that load may have read
        the token from the store before the delete landed."""
        candidates = [
            (expiry, digest)
            for digest, (owner, expiry, deleted) in self._consumed_refresh.items()
            if deleted and owned_by(owner) and digest not in self._refresh_loads_in_flight
        ]
        if not candidates:
            return False
        self._consumed_refresh.pop(min(candidates)[1], None)
        return True

    def _claim_refresh_digest(self, digest: str, entry: RefreshTokenEntry) -> None:
        """Record a used refresh token within the per-client and global caps.

        The global cap counts dynamic clients only, so open enrollment cannot
        block a static or managed connector from refreshing. Raises before
        recording anything when every digest at a cap is still needed to
        refuse a replay (its store delete has not landed)."""
        self._prune_expired_state()
        refused = TokenError(
            error="invalid_request",
            error_description="too many recently refreshed tokens",
        )
        used_by_client = sum(
            owner == entry.client_id for owner, _expiry, _deleted in self._consumed_refresh.values()
        )
        if (
            used_by_client >= self._max_consumed_refresh_per_client
            and not self._evict_deleted_refresh_digest(lambda owner: owner == entry.client_id)
        ):
            raise refused
        # Count after the per-client eviction: the digest it dropped may
        # have been the one holding the global cap full.
        if self._is_dynamic_client_id(entry.client_id):
            used_by_dynamic = sum(
                self._is_dynamic_client_id(owner)
                for owner, _expiry, _deleted in self._consumed_refresh.values()
            )
            if (
                used_by_dynamic >= self._max_consumed_refresh
                and not self._evict_deleted_refresh_digest(self._is_dynamic_client_id)
            ):
                raise refused
        self._consumed_refresh[digest] = (
            entry.client_id,
            entry.created_at + self._refresh_token_ttl,
            self._store is None,
        )

    def _dynamic_client_count(self) -> int:
        return sum(client_id not in self._static_client_ids for client_id in self._clients)

    def _evict_oldest_pending_client(self) -> bool:
        pending = {
            client_id: expires_at
            for client_id, expires_at in self._dynamic_client_expires_at.items()
            if client_id not in self._approved_dynamic_client_ids
        }
        if not pending:
            return False
        client_id = min(pending, key=pending.__getitem__)
        self._clients.pop(client_id, None)
        self._dynamic_client_expires_at.pop(client_id, None)
        return True

    def _evict_oldest_dynamic_client(self) -> bool:
        if not self._dynamic_client_expires_at:
            return False
        client_id = min(
            self._dynamic_client_expires_at,
            key=self._dynamic_client_expires_at.__getitem__,
        )
        self._clients.pop(client_id, None)
        self._dynamic_client_expires_at.pop(client_id, None)
        self._approved_dynamic_client_ids.discard(client_id)
        self._drop_cached_tokens({client_id})
        return True

    def _encode_auth_code(self, client: OAuthClientInformationFull,
                          params: AuthorizationParams) -> str:
        now = time.time()
        payload = {
            "v": 1,
            "nonce": secrets.token_urlsafe(18),
            "client_id": client.client_id,
            "redirect_uri": str(params.redirect_uri),
            "code_challenge": params.code_challenge,
            "scopes": params.scopes or [],
            "redirect_uri_provided_explicitly": params.redirect_uri_provided_explicitly,
            "created_at": now,
            "expires_at": now + self._auth_code_ttl,
            # A client omitting the indicator requests this server's sole
            # resource. Never infer an audience for an already-issued token.
            "resource": str(params.resource) if params.resource is not None else self.resource_url,
        }
        encoded = base64.urlsafe_b64encode(
            json.dumps(payload, separators=(",", ":"), sort_keys=True).encode()
        ).decode().rstrip("=")
        signature = hmac.new(
            self._auth_code_secret, f"ac1.{encoded}".encode(), hashlib.sha256
        ).digest()
        signed = base64.urlsafe_b64encode(signature).decode().rstrip("=")
        return f"ac1.{encoded}.{signed}"

    def _decode_auth_code(self, client: OAuthClientInformationFull,
                          code: str) -> AuthCodeEntry | None:
        try:
            prefix, encoded, signed = code.split(".", 2)
            if prefix != "ac1":
                return None
            expected = hmac.new(
                self._auth_code_secret, f"ac1.{encoded}".encode(), hashlib.sha256
            ).digest()
            actual = base64.urlsafe_b64decode(signed + "=" * (-len(signed) % 4))
            if not hmac.compare_digest(expected, actual):
                return None
            payload = json.loads(
                base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))
            )
            if (
                payload.get("v") != 1
                or payload.get("client_id") != client.client_id
                or float(payload["expires_at"]) <= time.time()
            ):
                return None
            return AuthCodeEntry(
                code=code,
                client_id=str(payload["client_id"]),
                redirect_uri=str(payload["redirect_uri"]),
                code_challenge=str(payload["code_challenge"]),
                scopes=list(payload.get("scopes") or []),
                redirect_uri_provided_explicitly=bool(
                    payload.get("redirect_uri_provided_explicitly", True)
                ),
                created_at=float(payload["created_at"]),
                expires_at=float(payload["expires_at"]),
                resource=payload.get("resource"),
            )
        except (ValueError, TypeError, KeyError, json.JSONDecodeError):
            return None

    def _consume_auth_code(self, entry: AuthCodeEntry) -> bool:
        self._prune_expired_state()
        digest = _digest(entry.code)
        if digest in self._consumed_auth_codes:
            return False
        used_by_client = sum(
            client_id == entry.client_id
            for client_id, _expiry in self._consumed_auth_codes.values()
        )
        # The global cap counts dynamic clients only, so open enrollment
        # cannot block a static or managed connector from signing in.
        used_by_dynamic = (
            sum(
                self._is_dynamic_client_id(client_id)
                for client_id, _expiry in self._consumed_auth_codes.values()
            )
            if self._is_dynamic_client_id(entry.client_id)
            else 0
        )
        if (
            used_by_client >= self._max_auth_codes_per_client
            or used_by_dynamic >= self._max_auth_codes
        ):
            raise TokenError(
                error="invalid_request",
                error_description="too many recently redeemed authorization codes",
            )
        self._consumed_auth_codes[digest] = (
            entry.client_id,
            entry.created_at + self._auth_code_ttl,
        )
        return True

    def _cache_access(self, entry: AccessToken) -> None:
        self._prune_expired_state()
        client_tokens = [
            token for token, cached in self._access_tokens.items()
            if cached.client_id == entry.client_id and token != entry.token
        ]
        if len(client_tokens) >= self._max_access_tokens_per_client:
            self._access_tokens.pop(client_tokens[0], None)
        # Global cap only with a store, where an evicted token reloads on its
        # next use; memory-only, eviction would revoke another client's token.
        # It counts and evicts dynamic clients' tokens only: if the store is
        # failing, eviction revokes, and open enrollment must not be able to
        # sign out a static or managed connector.
        if (
            self._store is not None
            and self._is_dynamic_client_id(entry.client_id)
            and entry.token not in self._access_tokens
        ):
            dynamic_tokens = [
                token for token, cached in self._access_tokens.items()
                if self._is_dynamic_client_id(cached.client_id)
            ]
            if len(dynamic_tokens) >= self._max_access_tokens:
                oldest = min(
                    dynamic_tokens,
                    key=lambda token: self._access_tokens[token].expires_at or 0,
                )
                self._access_tokens.pop(oldest, None)
        self._access_tokens[entry.token] = entry

    def _cache_refresh(self, entry: RefreshTokenEntry) -> None:
        self._prune_expired_state()
        client_tokens = [
            cached for cached in self._refresh_tokens.values()
            if cached.client_id == entry.client_id and cached.token != entry.token
        ]
        if len(client_tokens) >= self._max_refresh_tokens_per_client:
            oldest = min(client_tokens, key=lambda token: token.created_at)
            self._refresh_tokens.pop(oldest.token, None)
        if (
            self._store is not None
            and self._is_dynamic_client_id(entry.client_id)
            and entry.token not in self._refresh_tokens
        ):
            dynamic_tokens = [
                cached for cached in self._refresh_tokens.values()
                if self._is_dynamic_client_id(cached.client_id)
            ]
            if len(dynamic_tokens) >= self._max_refresh_tokens:
                oldest = min(dynamic_tokens, key=lambda token: token.created_at)
                self._refresh_tokens.pop(oldest.token, None)
        self._refresh_tokens[entry.token] = entry

    # -- persistence helpers ------------------------------------------------

    async def _persist_client(self, client: OAuthClientInformationFull) -> None:
        if (self._store is not None and client.client_id not in self._static_client_ids
                and not managed_client_id(client.client_id)):
            await self._store.set(
                f"client:{client.client_id}", client.model_dump_json(), CLIENT_STATE_TTL
            )

    async def _persist_access(self, entry: AccessToken) -> None:
        if self._store is None:
            return
        ttl = (entry.expires_at - int(time.time())) if entry.expires_at else self._access_token_ttl
        await self._store.set(
            f"at:{_digest(entry.token)}",
            entry.model_dump_json(exclude={"token"}),
            ttl,
        )

    async def _persist_refresh(self, entry: RefreshTokenEntry) -> None:
        if self._store is None:
            return
        ttl = int(entry.created_at + self._refresh_token_ttl - time.time())
        await self._store.set(
            f"rt:{_digest(entry.token)}",
            json.dumps({
                "client_id": entry.client_id,
                "scopes": list(entry.scopes),
                "created_at": entry.created_at,
                "resource": entry.resource,
            }),
            ttl,
        )

    async def _issued(self, client: OAuthClientInformationFull,
                      access: AccessToken, refresh: RefreshTokenEntry) -> None:
        if (client.client_id not in self._static_client_ids
                and not managed_client_id(client.client_id)):
            self._prune_expired_state()
            if (
                client.client_id not in self._clients
                and self._dynamic_client_count() >= self._max_dynamic_clients
            ):
                self._evict_oldest_dynamic_client()
            self._clients[client.client_id] = client
            self._approved_dynamic_client_ids.add(client.client_id)
            self._dynamic_client_expires_at[client.client_id] = time.time() + CLIENT_STATE_TTL
        # Cache only after the client bookkeeping: pruning or evicting a
        # client drops its cached tokens, so caching first could drop the new
        # tokens, or evict another client's token for a slot that the client
        # eviction then frees anyway. No await precedes this, so the tokens
        # are cached before any concurrent request can run.
        self._cache_access(access)
        self._cache_refresh(refresh)
        await self._persist_access(access)
        await self._persist_refresh(refresh)
        # A client that just got a token is in use; keep its registration.
        await self._persist_client(client)

    def _new_refresh(self, token: str, access: AccessToken) -> RefreshTokenEntry:
        now = time.time()
        return RefreshTokenEntry(
            token=token,
            client_id=access.client_id,
            scopes=access.scopes,
            resource=access.resource,
            created_at=now,
            expires_at=int(now + self._refresh_token_ttl),
        )

    def _generate_token(self, prefix: str = "at") -> str:
        """Generate a cryptographically random token."""
        raw = secrets.token_hex(32)
        return f"{prefix}_{raw}"

    def get_token_client_id(self, token: str) -> str | None:
        """Get the client_id associated with a bearer token, or None."""
        at = self._access_tokens.get(token)
        return at.client_id if at and hasattr(at, "client_id") else None

    def managed_connector_pkce_verifier(self, client_id: str) -> str:
        """Derive the compatibility verifier from the server key and connector ID."""
        message = b"unitares-managed-connector-pkce-v1\x00" + client_id.encode()
        digest = hmac.digest(self._secret.encode(), message, "sha256")
        return base64.urlsafe_b64encode(digest).decode().rstrip("=")

    async def managed_connector(
        self, client_id: str, *, raise_on_error: bool = False
    ) -> dict | None:
        if self.connector_registry is None:
            return None
        cache_entry = _REQUEST_CONNECTOR_CACHE.get()
        current_task = asyncio.current_task()
        cache = (
            cache_entry[1]
            if cache_entry is not None
            and current_task is not None
            and cache_entry[0] is current_task
            else None
        )
        if cache is not None and client_id in cache:
            cached = cache[client_id]
            if isinstance(cached, Exception):
                if raise_on_error:
                    raise ConnectorRegistryUnavailableError(
                        "Connector registry unavailable"
                    ) from cached
                return None
            return cached
        try:
            record = await self.connector_registry.get(client_id)
        except Exception as exc:
            if cache is not None:
                cache[client_id] = exc
            if (dropped := _CONNECTOR_LOG_BUDGET.take()) is not None:
                suffix = f" (dropped {dropped} similar lines)" if dropped else ""
                logger.warning(
                    "[OAUTH] Connector registry unavailable (%s); managed client refused%s",
                    type(exc).__name__,
                    suffix,
                )
            if raise_on_error:
                raise ConnectorRegistryUnavailableError(
                    "Connector registry unavailable"
                ) from exc
            return None
        if cache is not None:
            cache[client_id] = record
        return record

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        if managed_client_id(client_id):
            record = await self.managed_connector(client_id)
            if record is None:
                return None
            # `token_endpoint_auth_method="client_secret_post"` with `client_secret=None`
            # fails closed in the MCP SDK's default `ClientAuthenticator` ("Client is
            # registered for secret-based authentication but has no stored secret") if
            # a route is ever mounted without `ConnectorAuthenticator`.
            return OAuthClientInformationFull(
                client_id=client_id, client_name=record["name"],
                redirect_uris=record["redirect_uris"],
                token_endpoint_auth_method="client_secret_post",
                grant_types=["authorization_code", "refresh_token"],
                response_types=["code"], scope="mcp:tools",
            )
        client = self._clients.get(client_id)
        if client is None and self._store is not None:
            raw = await self._store.get(f"client:{client_id}")
            if raw:
                try:
                    client = OAuthClientInformationFull.model_validate_json(raw)
                except ValueError:
                    return None
                self._prune_expired_state()
                if self._dynamic_client_count() >= self._max_dynamic_clients:
                    self._evict_oldest_dynamic_client()
                self._clients[client_id] = client
                self._dynamic_client_expires_at[client_id] = time.time() + CLIENT_STATE_TTL
                self._approved_dynamic_client_ids.add(client_id)
        return client

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        if managed_client_id(client_info.client_id or ""):
            raise RegistrationError(error="invalid_client_metadata", error_description="reserved client namespace")
        self._prune_expired_state()
        if not client_info.client_id:
            client_info.client_id = f"unitares_{secrets.token_hex(16)}"
        if not client_info.client_secret:
            client_info.client_secret = secrets.token_hex(32)
        if not client_info.client_id_issued_at:
            client_info.client_id_issued_at = int(time.time())
        if (
            client_info.client_id not in self._clients
            and self._dynamic_client_count() >= self._max_dynamic_clients
            and not self._evict_oldest_pending_client()
        ):
            raise RegistrationError(
                error="invalid_client_metadata",
                error_description="dynamic client capacity reached",
            )
        # Memory only until a token is issued; abandoned registrations expire
        # quickly and may be evicted to admit another pending registration.
        self._clients[client_info.client_id] = client_info
        if (
            client_info.client_id not in self._static_client_ids
            and client_info.client_id not in self._approved_dynamic_client_ids
        ):
            self._dynamic_client_expires_at[client_info.client_id] = (
                time.time() + PENDING_CLIENT_TTL
            )

    def _matches_resource(self, resource: str | None) -> bool:
        """Only a provider without a configured audience accepts unbound grants."""
        return self.resource_url is None or resource == self.resource_url

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams,
    ) -> str:
        if params.resource is not None and not self._matches_resource(params.resource):
            raise AuthorizeError(error="invalid_request", error_description="Unknown MCP resource")
        managed = managed_client_id(client.client_id or "")
        if managed and await self.managed_connector(client.client_id) is None:
            raise AuthorizeError(error="unauthorized_client", error_description="connector is disabled or unavailable")
        if (
            not managed
            and not self._auto_approve
            and client.client_id not in self._static_client_ids
            and client.client_id not in self._approved_dynamic_client_ids
        ):
            raise AuthorizeError(
                error="access_denied",
                error_description=(
                    "dynamic OAuth clients require explicit operator approval; "
                    "pre-register this client or enable auto-approval deliberately"
                ),
            )
        code = self._encode_auth_code(client, params)

        query = {"code": code}
        if params.state:
            query["state"] = params.state
        redirect = str(params.redirect_uri)
        separator = "&" if "?" in redirect else "?"
        return f"{redirect}{separator}{urlencode(query)}"

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str,
    ) -> AuthCodeEntry | None:
        if _digest(authorization_code) in self._consumed_auth_codes:
            return None
        return self._decode_auth_code(client, authorization_code)

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthCodeEntry,
    ) -> OAuthToken:
        if not self._matches_resource(authorization_code.resource):
            raise TokenError(error="invalid_grant", error_description="Wrong MCP resource")
        # Claim the code before minting anything, as exchange_refresh_token
        # claims its token: load_authorization_code only reads, so two
        # requests carrying the same code could both pass it. Whichever pops
        # the entry redeems it; the other gets invalid_grant, so a code yields
        # one token pair at most (RFC 6749 section 4.1.2).
        if not self._consume_auth_code(authorization_code):
            raise TokenError(
                error="invalid_grant",
                error_description="authorization code already used",
            )

        access_token_str = self._generate_token("at")
        refresh_token_str = self._generate_token("rt")
        expires_at = int(time.time()) + self._access_token_ttl

        access = AccessToken(
            token=access_token_str,
            client_id=client.client_id,
            scopes=authorization_code.scopes or ["mcp:tools"],
            expires_at=expires_at,
            resource=authorization_code.resource,
        )

        refresh = self._new_refresh(refresh_token_str, access)
        await self._issued(
            client,
            access,
            refresh,
        )

        return OAuthToken(
            access_token=access_token_str,
            token_type="Bearer",
            expires_in=self._access_token_ttl,
            scope=" ".join(authorization_code.scopes) if authorization_code.scopes else "mcp:tools",
            refresh_token=refresh_token_str,
        )

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str,
    ) -> RefreshTokenEntry | None:
        # The SDK calls exchange_refresh_token after this returns with no
        # await in between, so marking the load in flight until it returns
        # keeps its digest from being evicted before the exchange claims it.
        digest = _digest(refresh_token)
        self._refresh_loads_in_flight[digest] = self._refresh_loads_in_flight.get(digest, 0) + 1
        try:
            return await self._load_refresh_token(client, refresh_token)
        finally:
            remaining = self._refresh_loads_in_flight.pop(digest, 1) - 1
            if remaining > 0:
                self._refresh_loads_in_flight[digest] = remaining

    async def _load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str,
    ) -> RefreshTokenEntry | None:
        if managed_client_id(client.client_id) and await self.managed_connector(client.client_id) is None:
            return None
        if _digest(refresh_token) in self._consumed_refresh:
            return None
        entry = self._refresh_tokens.get(refresh_token)
        if entry is None and self._store is not None and refresh_token.startswith("rt_"):
            raw = await self._store.get(f"rt:{_digest(refresh_token)}")
            if raw:
                try:
                    data = json.loads(raw)
                    created = float(data["created_at"])
                    entry = RefreshTokenEntry(
                        token=refresh_token,
                        client_id=str(data["client_id"]),
                        scopes=list(data.get("scopes") or []),
                        created_at=created,
                        expires_at=int(created + self._refresh_token_ttl),
                        resource=data.get("resource"),
                    )
                except (ValueError, KeyError, TypeError):
                    return None
        if entry is None:
            return None
        if entry.client_id != client.client_id:
            return None
        if not self._matches_resource(entry.resource):
            return None
        if entry.is_expired(self._refresh_token_ttl) or await self._revoked_after(entry):
            self._refresh_tokens.pop(refresh_token, None)
            if self._store is not None:
                await self._store.delete(f"rt:{_digest(refresh_token)}")
            return None
        # Re-check after the awaits: a concurrent exchange may have consumed
        # it meanwhile, and re-caching it would outlive its digest's eviction.
        if _digest(refresh_token) in self._consumed_refresh:
            return None
        if refresh_token not in self._refresh_tokens:
            self._cache_refresh(entry)
        return entry

    async def exchange_refresh_token(
        self,
        client: OAuthClientInformationFull,
        refresh_token: RefreshTokenEntry,
        scopes: list[str],
    ) -> OAuthToken:
        if not self._matches_resource(refresh_token.resource):
            raise TokenError(error="invalid_grant", error_description="Wrong MCP resource")
        # Claim before any await: load_refresh_token awaits the store, so two
        # requests with the same token can both pass it. Only the one that
        # records the digest as consumed proceeds; the other gets invalid_grant.
        # Recording it before any await also stops a later load from reloading
        # the token from the store while, or if, its delete lags.
        digest = _digest(refresh_token.token)
        if digest in self._consumed_refresh:
            raise TokenError(
                error="invalid_grant", error_description="refresh token already used"
            )
        self._claim_refresh_digest(digest, refresh_token)
        self._refresh_tokens.pop(refresh_token.token, None)
        if self._store is not None:
            if await self._store.delete(f"rt:{digest}"):
                claimed = self._consumed_refresh.get(digest)
                if claimed is not None:
                    self._consumed_refresh[digest] = (claimed[0], claimed[1], True)
            else:
                # This process refuses it (consumed set); another process, or
                # this one after a restart, would not until it expires.
                logger.error(
                    "A used refresh token could NOT be deleted from the durable store "
                    "(PostgreSQL and/or legacy Redis); it stays redeemable after a "
                    "restart until it expires"
                )

        access_token_str = self._generate_token("at")
        new_refresh_str = self._generate_token("rt")
        expires_at = int(time.time()) + self._access_token_ttl
        effective_scopes = scopes or refresh_token.scopes or ["mcp:tools"]

        access = AccessToken(
            token=access_token_str,
            client_id=client.client_id,
            scopes=effective_scopes,
            expires_at=expires_at,
            resource=refresh_token.resource,
        )

        refresh = self._new_refresh(new_refresh_str, access)
        await self._issued(
            client,
            access,
            refresh,
        )

        return OAuthToken(
            access_token=access_token_str,
            token_type="Bearer",
            expires_in=self._access_token_ttl,
            scope=" ".join(effective_scopes),
            refresh_token=new_refresh_str,
        )

    async def load_access_token(
        self, token: str, *, raise_on_error: bool = False
    ) -> AccessToken | None:
        entry = self._access_tokens.get(token)
        # Every bearer on every request reaches this (the SDK's auth middleware
        # and the /mcp gate), including static allowlist and REST tokens that
        # were never stored; only a token this provider minted can be there.
        if entry is None and self._store is not None and token.startswith("at_"):
            raw = await self._store.get(f"at:{_digest(token)}")
            if raw:
                try:
                    entry = AccessToken.model_validate({**json.loads(raw), "token": token})
                except (ValueError, TypeError):
                    return None
                self._cache_access(entry)
        if entry is None:
            return None
        if not self._matches_resource(entry.resource):
            return None
        if entry.expires_at and entry.expires_at < int(time.time()):
            self._access_tokens.pop(token, None)
            return None
        if (
            managed_client_id(entry.client_id)
            and await self.managed_connector(
                entry.client_id, raise_on_error=raise_on_error
            )
            is None
        ):
            return None
        return entry

    async def _revoked_after(self, entry: RefreshTokenEntry) -> bool:
        """True if the client's refresh tokens were revoked after this one was
        issued. A marker, because a restarted process cannot enumerate the
        persisted refresh tokens it has not loaded."""
        if self._store is None:
            return False
        raw = await self._store.get(f"revoked:{entry.client_id}")
        try:
            return raw is not None and entry.created_at <= float(raw)
        except ValueError:
            return False

    async def revoke_token(self, token: AccessToken | RefreshTokenEntry) -> None:
        if isinstance(token, AccessToken):
            self._access_tokens.pop(token.token, None)
            to_remove = [k for k, v in self._refresh_tokens.items()
                         if v.client_id == token.client_id]
            for k in to_remove:
                del self._refresh_tokens[k]
            if self._store is not None:
                # Marker first: it is what refuses the client's persisted refresh
                # tokens this process never loaded.
                marked = await self._store.set(
                    f"revoked:{token.client_id}", repr(time.time()), self._refresh_token_ttl
                )
                deleted = await self._store.delete(
                    f"at:{_digest(token.token)}", *(f"rt:{_digest(k)}" for k in to_remove)
                )
                if not (marked and deleted):
                    logger.error(
                        "OAuth revocation for a client did NOT reach the store "
                        "(PostgreSQL and/or legacy Redis); its persisted tokens stay "
                        "valid until they expire or the revocation is repeated"
                    )
        elif isinstance(token, RefreshTokenEntry):
            self._refresh_tokens.pop(token.token, None)
            if self._store is not None and not await self._store.delete(
                f"rt:{_digest(token.token)}"
            ):
                logger.error(
                    "OAuth refresh-token revocation did NOT reach the store "
                    "(PostgreSQL and/or legacy Redis); the token stays valid until "
                    "it expires or is revoked again"
                )


def build_static_client(
    client_id: str,
    client_secret: str,
    redirect_uris: list[str],
) -> OAuthClientInformationFull:
    """Build a pre-registered confidential client for a non-DCR connector.

    Registered as ``client_secret_post``; :class:`StaticClientBasicAuthShim`
    lets the same client authenticate with HTTP Basic, since the connector's
    choice between the two is not documented.
    """
    if not client_id or not client_secret:
        raise ValueError("static OAuth client needs both a client_id and a client_secret")
    if managed_client_id(client_id):
        logger.error(
            "[OAUTH] Static OAuth client_id uses the reserved "
            "unitares_connector_ prefix; rename UNITARES_OAUTH_STATIC_CLIENT_ID"
        )
        raise ValueError(
            "static OAuth client_id cannot use the reserved unitares_connector_ prefix"
        )
    if not redirect_uris:
        raise ValueError("static OAuth client needs at least one redirect URI")
    return OAuthClientInformationFull(
        client_id=client_id,
        client_secret=client_secret,
        client_id_issued_at=int(time.time()),
        redirect_uris=redirect_uris,
        token_endpoint_auth_method="client_secret_post",
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        scope="mcp:tools",
    )


def static_clients_from_env() -> list[OAuthClientInformationFull]:
    """Build the static client from the environment, or none if unconfigured.

    Any one of the three variables set means the operator asked for a static
    client, so an incomplete set raises (failing OAuth setup, which closes the
    gated route) instead of silently registering nothing.
    """
    client_id = os.environ.get("UNITARES_OAUTH_STATIC_CLIENT_ID", "")
    client_secret = os.environ.get("UNITARES_OAUTH_STATIC_CLIENT_SECRET", "")
    redirects = os.environ.get("UNITARES_OAUTH_STATIC_REDIRECT_URIS", "")
    if not (client_id or client_secret or redirects):
        return []
    return [
        build_static_client(
            client_id=client_id,
            client_secret=client_secret,
            redirect_uris=[u.strip() for u in redirects.split(",") if u.strip()],
        )
    ]


class StaticClientBasicAuthShim:
    """Compatibility rewrites for the static client only, ahead of the SDK.

    ``POST /token``: HTTP Basic client auth is moved into form fields. The SDK
    authenticates a client only by its registered method, and its Basic path
    still requires ``client_id`` in the form body, which RFC 6749 §2.3.1
    clients commonly omit. Either style then reaches the
    ``client_secret_post`` check.

    With ``pkce_verifier`` set, two more rewrites let a confidential connector
    that does not implement PKCE (the SDK requires it on every flow) sign in:

    - ``/authorize`` without ``code_challenge`` gets one derived from the
      server-held verifier, and requested scopes are narrowed to
      ``mcp:tools`` (dropped if nothing remains) instead of failing with
      ``invalid_scope``.
    - ``POST /token`` for an authorization code without ``code_verifier``
      gets that verifier.

    PKCE guards a public client's code in transit; this client must present
    its secret to redeem a code, which OAuth 2.0 accepts in place of PKCE for
    confidential clients. A request's own PKCE is never altered; scope
    narrowing applies to every static-client ``/authorize`` and
    refresh-token request. Every other client passes through untouched.
    """

    def __init__(self, app, *, client_id: str, pkce_verifier: str | None = None,
                 path: str = "/token", authorize_path: str = "/authorize"):
        self.app = app
        self._client_id = client_id
        self._verifier = pkce_verifier
        self._challenge = _s256(pkce_verifier) if pkce_verifier else None
        self._path = path
        self._authorize_path = authorize_path

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        path, method = scope.get("path"), scope.get("method")
        if self._verifier and path == self._authorize_path and method == "GET":
            fields = parse_qsl(scope.get("query_string", b"").decode("latin-1"), keep_blank_values=True)
            if dict(fields).get("client_id") == self._client_id:
                fields = self._authorize_fields(fields)
                scope = {**scope, "query_string": urlencode(fields).encode()}
            await self.app(scope, receive, send)
            return
        if method != "POST" or path not in (self._path, self._authorize_path):
            await self.app(scope, receive, send)
            return
        creds = _basic_credentials(scope) if path == self._path else None
        if path == self._authorize_path and not self._verifier:
            await self.app(scope, receive, send)
            return
        if path == self._path and creds is None and not self._verifier:
            await self.app(scope, receive, send)
            return
        if creds is not None and creds[0] != self._client_id:
            await self.app(scope, receive, send)
            return

        # A bounded peek, whoever the caller (the client_id is public): reading
        # stops at the first message that takes the body past _MAX_TOKEN_BODY
        # (so at most that plus one server-delivered message is held). An
        # oversize body, a mid-body disconnect or any other client's request
        # goes on to the SDK as the untouched stream.
        if not _is_urlencoded(scope):
            await self.app(scope, receive, send)
            return
        _seen, body, complete, passthrough = await _peek_body(receive, _MAX_TOKEN_BODY)
        if not complete or b";" in body:
            # A raw ";" never appears in a properly urlencoded body, and
            # Starlette splits on it where parse_qsl does not; don't guess.
            await self.app(scope, passthrough, send)
            return

        fields = parse_qsl(body.decode("utf-8", errors="replace"), keep_blank_values=True)
        values = dict(fields)
        # The SDK authenticates the form client_id when present; decide on
        # that, and leave a request whose Basic and form ids disagree alone.
        form_id = values.get("client_id")
        if creds is not None and form_id and form_id != creds[0]:
            await self.app(scope, passthrough, send)
            return
        client = form_id or (creds[0] if creds is not None else None)
        if client != self._client_id:
            await self.app(scope, passthrough, send)
            return
        present = set(values)
        if path == self._authorize_path:
            fields = self._authorize_fields(fields)
        else:
            if creds is not None:
                if "client_id" not in present:
                    fields.append(("client_id", creds[0]))
                if "client_secret" not in present:
                    fields.append(("client_secret", creds[1]))
            if (
                self._verifier
                and values.get("grant_type") == "authorization_code"
                and not values.get("code_verifier")
            ):
                fields = [(k, v) for k, v in fields if k != "code_verifier"]
                fields.append(("code_verifier", self._verifier))
            if self._verifier and values.get("grant_type") == "refresh_token":
                # A connector that re-sends its originally requested scope on
                # refresh would otherwise lose the session an hour after linking.
                fields = _narrow_scope(fields)
        new_body = urlencode(fields).encode()

        headers = [
            (k, v)
            for k, v in scope.get("headers", [])
            if k.lower() not in (b"content-length",)
            and not (creds is not None and k.lower() == b"authorization")
        ]
        headers.append((b"content-length", str(len(new_body)).encode()))
        await self.app({**scope, "headers": headers}, _replay([_body_message(new_body)]), send)

    def _authorize_fields(self, fields: list[tuple[str, str]]) -> list[tuple[str, str]]:
        values = dict(fields)
        out = _narrow_scope(fields)
        if not values.get("code_challenge"):
            # Absent or blank: a blank challenge is no PKCE at all.
            out = [(k, v) for k, v in out if k not in ("code_challenge", "code_challenge_method")]
            out += [("code_challenge", self._challenge), ("code_challenge_method", "S256")]
        return out


def _narrow_scope(fields: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Keep only ``mcp:tools`` from a requested scope; drop the parameter if
    nothing remains (the SDK then uses the client's or grant's scope)."""
    values = dict(fields)
    out = [(k, v) for k, v in fields if k != "scope"]
    kept = [s for s in (values.get("scope") or "").split() if s == "mcp:tools"]
    if kept:
        out.append(("scope", " ".join(kept)))
    return out


def _is_urlencoded(scope) -> bool:
    """Only an application/x-www-form-urlencoded body is parsed here (RFC 6749);
    the SDK also accepts multipart, which is passed through untouched."""
    for key, value in scope.get("headers", []):
        if key.lower() == b"content-type":
            return value.decode("latin-1").split(";")[0].strip().lower() == \
                "application/x-www-form-urlencoded"
    return False


def _content_type(scope) -> str:
    for key, value in scope.get("headers", []):
        if key.lower() == b"content-type":
            return value.decode("latin-1").split(";")[0].strip().lower() or "-"
    return "-"


def static_pkce_verifier(client_secret: str) -> str:
    """Server-held PKCE verifier for the static client, derived from its
    secret so it is stable across restarts and never leaves the server."""
    digest = hmac.new(client_secret.encode(), b"unitares-static-client-pkce", hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def _s256(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")


def _body_message(body: bytes) -> dict:
    return {"type": "http.request", "body": body, "more_body": False}


_OAUTH_LOG_PATHS = ("/authorize", "/token")
_LOG_FIELD_CAP = 120


def _log_safe(value) -> str:
    """Caller-supplied, so quote it (a space or ``->`` inside would fake
    another field), escape control characters (a newline would forge a line)
    and cap the length."""
    text = "-" if value is None else str(value)
    if len(text) > _LOG_FIELD_CAP:
        text = text[:_LOG_FIELD_CAP] + "..."
    return json.dumps(text, ensure_ascii=True)


def _strip_queries(text):
    """Drop URL userinfo, query strings and fragments from an error
    description (the SDK echoes an unregistered redirect URI in full)."""
    if not text:
        return text
    text = re.sub(r"//[^/\s'\"@]*@", "//", str(text))
    # Everything from "?" to whitespace: a custom-scheme redirect URI need
    # not percent-encode quotes, so stopping at a quote would leak the rest.
    text = re.sub(r"#\S*", "#...", text)
    return re.sub(r"\?\S*", "?...", text)


def _url_for_log(url: str | None, *, host_only: bool = False) -> str:
    """A caller-supplied URL reduced to what is safe to log: no userinfo, no
    query or fragment. Unparseable input is named as such, never raised."""
    if not url:
        return "-"
    # Userinfo before any "/", "?" or "#", with or without a scheme:
    # urlparse reads "user:pass@host" as scheme "user", keeping the password.
    url = re.sub(r"^([A-Za-z][\w+.-]*://)?[^/?#@]*@", r"\1", url)
    try:
        parts = urlparse(url)
        host = parts.netloc.rsplit("@", 1)[-1]
    except ValueError:
        return "unparseable"
    if host_only:
        return host or "-"
    return f"{parts.scheme}://{host}{parts.path}" if parts.scheme else (host + parts.path or "-")


def _attempt_facts(path: str, values: dict, basic) -> dict:
    facts = {
        "client": values.get("client_id") or (basic[0] if basic else None),
        "auth": "basic" if basic else ("post" if "client_secret" in values else "none"),
    }
    if path == "/authorize":
        facts.update(
            pkce="yes" if values.get("code_challenge") else "no",
            scope=values.get("scope") or "-",
            redirect_host=_url_for_log(values.get("redirect_uri"), host_only=True),
            resource=_url_for_log(values.get("resource")),
        )
    else:
        facts.update(
            grant=values.get("grant_type") or "-",
            verifier="yes" if values.get("code_verifier") else "no",
        )
    return facts


async def _peek_body(receive, limit: int):
    """Read a request body's prefix without consuming it: stop at the first
    message that takes it past ``limit`` (so at most ``limit`` plus one
    server-delivered message is held; the server holds that message anyway).

    Returns (messages seen, body prefix, whether the whole body was read, a
    receive callable that replays the seen messages and then continues the
    original stream)."""
    seen: list[dict] = []
    body = bytearray()
    complete = False
    while True:
        message = await receive()
        seen.append(message)
        if message["type"] != "http.request":
            break
        body += message.get("body", b"")
        if not message.get("more_body", False):
            complete = True
            break
        if len(body) > limit:
            break
    pending = list(seen)

    async def chained():
        # Replay what was read, then hand back to the real stream, which
        # blocks until the client really leaves; never invent a disconnect.
        if pending:
            return pending.pop(0)
        return await receive()

    return seen, bytes(body), complete and len(body) <= limit, chained


class _LineBudget:
    """At most ``per_window`` [OAUTH] lines per ``window`` seconds, so anyone
    who can reach /authorize or /token cannot grow the log at request rate.
    ``take`` returns None when the line must be dropped, else the number of
    lines dropped since the last one logged."""

    def __init__(self, per_window: int = 60, window: float = 60.0):
        self._per_window = per_window
        self._window = window
        self._start = 0.0
        self._used = 0
        self._dropped = 0

    def take(self) -> int | None:
        now = time.monotonic()
        if now - self._start >= self._window:
            self._start, self._used = now, 0
        if self._used >= self._per_window:
            self._dropped += 1
            return None
        self._used += 1
        dropped, self._dropped = self._dropped, 0
        return dropped


_LOG_BUDGET = _LineBudget()
#: A separate budget for lines naming the static client, so a flood of other
#: callers cannot crowd out the connector's own failures. (A caller that
#: spoofs the static client id can still spend this one; it is public.)
_STATIC_LOG_BUDGET = _LineBudget()
_CONNECTOR_LOG_BUDGET = _LineBudget()
_REQUEST_CONNECTOR_CACHE: contextvars.ContextVar[
    tuple[asyncio.Task[object] | None, dict[str, dict | None | Exception]] | None
] = contextvars.ContextVar("_REQUEST_CONNECTOR_CACHE", default=None)


class OAuthAttemptLogger:
    """Log one line per ``/authorize`` and ``/token`` request: client, PKCE
    and scope facts, the auth style, the status and any OAuth error.

    Without it a failed connector sign-in does not say WHY: an access log,
    where enabled, records only the request line and status. This line adds
    the OAuth error, PKCE and scope facts, and the auth style. The line
    itself never carries a secret, a code, a verifier, a token, URL userinfo
    or a URL query (the access log's request line is a separate matter). Installed outside ``StaticClientBasicAuthShim``
    so it sees what the client actually sent, not the compat rewrite (other
    outer layers ignore these paths). Never changes a response: it only reads
    a prefix of a POST body and passes the whole stream on. GET and POST are
    logged; other methods (CORS preflight, HEAD) are not. Lines are
    rate-limited by two ``_LineBudget``s of 60 a minute each: one for lines
    naming the static client, one for all others; drops are counted in the
    next line.
    """

    def __init__(self, app, *, static_client_id: str | None = None):
        self.app = app
        self._static_client_id = static_client_id

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http" or scope.get("path") not in _OAUTH_LOG_PATHS:
            await self.app(scope, receive, send)
            return
        path, method = scope["path"], scope.get("method")
        if method == "GET":
            fields = parse_qsl(scope.get("query_string", b"").decode("latin-1"), keep_blank_values=True)
        elif method == "POST":
            # Read a prefix only, then hand the SDK the whole stream untouched:
            # an oversize body or a mid-body disconnect reaches it exactly as
            # it would without this logger.
            unparsed_reason = None
            if not _is_urlencoded(scope):
                fields = None
                unparsed_reason = f"content-type {_content_type(scope)}"
            else:
                seen, body, complete, receive = await _peek_body(receive, _MAX_TOKEN_BODY)
                fields = (
                    parse_qsl(body.decode("utf-8", errors="replace"), keep_blank_values=True)
                    if complete else None
                )
                if not complete:
                    unparsed_reason = f"over {_MAX_TOKEN_BODY} bytes or disconnected"
                elif b";" in body:
                    # Starlette splits on ";" where parse_qsl does not; a raw
                    # ";" is never urlencoded, so report instead of guessing.
                    fields, unparsed_reason = None, "raw ';' in body"
        else:
            await self.app(scope, receive, send)
            return
        # Observing must never change the response: any failure to describe
        # the request degrades the log line, not the request.
        try:
            if fields is None:
                # Unparsed body: report that, never defaults as if observed.
                basic = _basic_credentials(scope)
                facts = {"body": f"unparsed ({unparsed_reason})"}
                if basic:
                    facts["client"] = basic[0]
            else:
                facts = _attempt_facts(path, dict(fields), _basic_credentials(scope))
        except Exception as exc:
            facts = {"facts": f"unavailable ({type(exc).__name__})"}

        outcome = {"status": None, "error": None, "error_description": None}

        async def logging_send(message):
            if message["type"] == "http.response.start":
                outcome["status"] = message.get("status")
                for k, v in message.get("headers", []):
                    if k.lower() == b"location":
                        try:
                            q = dict(parse_qsl(urlparse(v.decode("latin-1")).query))
                        except ValueError:
                            q = {}
                        outcome["error"] = q.get("error")
                        outcome["error_description"] = q.get("error_description")
            elif message["type"] == "http.response.body" and outcome["status"] and outcome["status"] >= 400:
                try:
                    data = json.loads(message.get("body", b"") or b"{}")
                    outcome["error"] = outcome["error"] or data.get("error")
                    outcome["error_description"] = outcome["error_description"] or data.get("error_description")
                except (ValueError, AttributeError):
                    pass
            await send(message)

        try:
            await self.app(scope, receive, logging_send)
        except Exception as exc:
            # Starlette's ServerErrorMiddleware (outside this one) sends the
            # 500, so no response start passes through here: say so.
            if outcome["status"] is None:
                outcome["status"] = 500
                outcome["error"] = "unhandled_exception"
                outcome["error_description"] = type(exc).__name__
            raise
        finally:
            # No return in this finally: it would swallow the app's exception.
            budget = (
                _STATIC_LOG_BUDGET
                if self._static_client_id and facts.get("client") == self._static_client_id
                else _LOG_BUDGET
            )
            suppressed = budget.take()
            if suppressed:
                logger.info("[OAUTH] %d attempt line(s) suppressed by the rate limit", suppressed)
            if suppressed is not None:
                logger.info(
                    "[OAUTH] %s %s -> %s%s",
                    path.strip("/"),
                    " ".join(f"{k}={_log_safe(v)}" for k, v in facts.items()),
                    outcome["status"],
                    (
                        f" error={_log_safe(outcome['error'])}"
                        f" ({_log_safe(_strip_queries(outcome['error_description']))})"
                        if outcome["error"] else ""
                    ),
                )


_MAX_TOKEN_BODY = 64 * 1024


def _basic_credentials(scope) -> tuple[str, str] | None:
    for key, value in scope.get("headers", []):
        if key.lower() != b"authorization":
            continue
        scheme, _, encoded = value.decode("latin-1").partition(" ")
        if scheme.lower() != "basic":
            return None
        try:
            decoded = base64.b64decode(encoded.strip(), validate=True).decode("utf-8")
        except (binascii.Error, UnicodeDecodeError):
            return None
        client_id, sep, client_secret = decoded.partition(":")
        if not sep:
            return None
        return unquote(client_id), unquote(client_secret)
    return None


def _replay(messages):
    pending = list(messages)

    async def receive():
        if pending:
            return pending.pop(0)
        return {"type": "http.disconnect"}

    return receive
