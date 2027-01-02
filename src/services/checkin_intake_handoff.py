"""Pre-DB-wait check-in intake hand-off, 5 s receipt deadline, and §7.1 timing.

Stage 2 of ``docs/proposals/active/checkin-intake-on-beam-v0.md`` (§4.5, §5,
§6 Criterion 8, §7.1, §7.2). Strictly **OFF** by default unless
``UNITARES_CHECKIN_INTAKE_HANDOFF=1``.

When OFF (default):
- Zero outbound HTTP calls to BEAM.
- Zero delivery grants minted.
- Byte-compatible existing check-in behavior.

When ON:
- Eligible check-ins (``process_agent_update`` / ``sync_state``, not
  ``receipt_only=True``, not an internal intake replay, not a UDS
  substrate-claimed resident) resolve caller identity WITHOUT touching
  PostgreSQL (verified ``continuity_token`` or Redis/in-memory session cache).
- Cold/unverified callers without PG fall back honestly to the direct Python
  path (a delivery grant is never minted for an unverified caller).
- UDS substrate-claimed residents are excluded in v0 and routed straight to
  the direct Python path so direct and queued paths never share an identity.
- Python fixes the effective ``idempotency_key``, mints an opaque signed
  ``delivery_grant``, registers an in-process completion waiter, and submits
  to BEAM ``POST /v1/checkin-intake/submit``.
- Requires BEAM's durable HTTP 202 sync ack BEFORE returning any pending
  receipt; fails open to the direct Python path when BEAM is unreachable,
  off, draining, full, or fenced.
- Waits up to ``UNITARES_CHECKIN_INTAKE_DEADLINE_MS`` (default 5000 ms) for
  BEAM-driven delivery to complete with a terminal outcome (never waking early
  on retryable PG/transport errors):
  - Completed within deadline -> returns the real full Python assessment reply.
  - Deadline elapsed after durable BEAM sync -> returns the explicit §4.5
    ``accepted_pending`` receipt.
- On authenticated internal intake delivery (``POST /v1/tools/call`` carrying
  ``X-Unitares-Intake-Bearer`` verified against ``LEASE_PLANE_BEARER_TOKEN``
  plus ``delivery_grant``), Python verifies the grant fail-closed, runs FULL
  live PG identity/pause/archive/revocation/admission checks, enforces
  ``claims.agent_uuid == live_pg_agent_uuid``, annotates delivered replies with
  ``received_at``, ``intake_delay_ms``, and ``late``, and wakes any active
  in-process waiter.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import contextvars
import copy
from dataclasses import dataclass
from datetime import datetime, timezone
import hmac
import http.client
import json
import os
import secrets
import time
from typing import Any, Awaitable, Callable, Mapping, MutableMapping
from urllib.parse import urlsplit

from mcp.types import TextContent

from src.logging_utils import get_logger
from src.services.checkin_delivery_grant import (
    DeliveryGrantClaims,
    DeliveryGrantConfigError,
    contains_delivery_grant,
    extract_transport_provenance,
    mint_delivery_grant,
    strip_delivery_grant,
    verify_delivery_grant,
)

logger = get_logger(__name__)

HANDOFF_ENABLED_ENV = "UNITARES_CHECKIN_INTAKE_HANDOFF"
DEADLINE_MS_ENV = "UNITARES_CHECKIN_INTAKE_DEADLINE_MS"

DEFAULT_DEADLINE_MS = 5_000
MIN_DEADLINE_MS = 50
MAX_DEADLINE_MS = 60_000

_SUBMIT_PATH = "/v1/checkin-intake/submit"
_SUBMIT_TIMEOUT_S = 2.5
_REDIS_LOOKUP_TIMEOUT_S = 0.5
_WARN_INTERVAL_S = 60.0

INTERNAL_INTAKE_HEADER = "x-unitares-checkin-intake"
INTERNAL_INTAKE_BEARER_HEADER = "x-unitares-intake-bearer"
INTERNAL_RECEIVED_AT_HEADER = "x-unitares-checkin-received-at"
_INTAKE_HEADERS = frozenset(
    {
        INTERNAL_INTAKE_HEADER,
        INTERNAL_INTAKE_BEARER_HEADER,
        INTERNAL_RECEIVED_AT_HEADER,
    }
)

# Must stay aligned with Elixir Classifier.@retry_codes so a retryable DB fault
# during a stall never wakes an ingress waiter early with a transient error.
_RETRYABLE_ERROR_CODES = frozenset(
    {
        "CHECKPOINT_UNCONFIRMED",
        "LOCK_TIMEOUT",
        "REGISTRY_UNAVAILABLE",
        "TIMEOUT",
        "CONNECTION_ERROR",
        "DATABASE_ERROR",
        "RESOURCE_LOCKED",
        "LOOP_DETECTED",
        "UNEXPECTED_ERROR",
    }
)
_RETRYABLE_IDENTITY_FAILURES = frozenset({"pg_lookup_exception", "unusable_result"})
_RETRYABLE_RESUME_REASONS = frozenset({"substrate_check_unavailable"})

_last_warn_at: float = 0.0


def handoff_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Whether Python hands eligible check-ins to BEAM before the first DB wait (off by default)."""
    raw = (
        os.getenv("UNITARES_CHECKIN_INTAKE_HANDOFF", "0")
        if environ is None
        else (environ.get(HANDOFF_ENABLED_ENV) or "0")
    )
    return raw.strip() == "1"


def handoff_deadline_ms(environ: Mapping[str, str] | None = None) -> int:
    """Milliseconds Python waits for BEAM check-in delivery before returning an accepted_pending receipt."""
    raw = (
        os.getenv("UNITARES_CHECKIN_INTAKE_DEADLINE_MS", "5000")
        if environ is None
        else (environ.get(DEADLINE_MS_ENV) or "")
    )
    raw = raw.strip()
    if not raw:
        return DEFAULT_DEADLINE_MS
    try:
        parsed = int(raw)
    except ValueError:
        return DEFAULT_DEADLINE_MS
    if parsed < MIN_DEADLINE_MS or parsed > MAX_DEADLINE_MS:
        return DEFAULT_DEADLINE_MS
    return parsed


def _rate_limited_warning(msg: str, *args: Any) -> None:
    global _last_warn_at
    now = time.monotonic()
    if now - _last_warn_at >= _WARN_INTERVAL_S:
        _last_warn_at = now
        logger.warning(msg, *args)


def is_checkin_tool(tool_name: str) -> bool:
    """Whether ``tool_name`` resolves to the canonical check-in tool."""
    from src.mcp_handlers.tool_stability import resolve_tool_alias

    return resolve_tool_alias(tool_name)[0] == "process_agent_update"


# ---------------------------------------------------------------------------
# Active delivery & re-entrancy contextvars
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class IntakeDeliveryContext:
    """Context installed ONLY for an authenticated internal intake delivery."""

    claims: DeliveryGrantClaims | None
    is_internal_delivery: bool = True
    receipt_only: bool = False
    grant_expired_on_lookup: bool = False


_active_delivery: contextvars.ContextVar[IntakeDeliveryContext | None] = (
    contextvars.ContextVar("checkin_intake_active_delivery", default=None)
)
_in_handoff: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "checkin_intake_in_handoff", default=False
)


def get_active_intake_delivery() -> IntakeDeliveryContext | None:
    return _active_delivery.get()


def set_active_intake_delivery(
    ctx: IntakeDeliveryContext | None,
) -> contextvars.Token[IntakeDeliveryContext | None]:
    return _active_delivery.set(ctx)


def reset_active_intake_delivery(
    token: contextvars.Token[IntakeDeliveryContext | None],
) -> None:
    _active_delivery.reset(token)


# ---------------------------------------------------------------------------
# In-process waiter registry & bounded delivery-timing cache
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DeliveryTiming:
    received_at: str
    intake_delay_ms: int
    late: bool
    recorded_monotonic: float


class DeliveryWaiterRegistry:
    """Coordinates ingress callers waiting up to 5 s for BEAM callback delivery.

    Registered BEFORE ``POST /v1/checkin-intake/submit`` so a fast BEAM callback
    cannot race ahead of waiter registration. Keyed by
    ``(agent_uuid, idempotency_key, content_digest)`` so concurrent requests with
    the same key but conflicting content NEVER cross-resolve each other's waiters.
    """

    def __init__(
        self,
        *,
        max_completed: int = 2000,
        completed_ttl_s: float = 900.0,
        early_result_ttl_s: float = 30.0,
        max_pending_agents: int = 4096,
        pending_ttl_s: float = 14400.0,
    ) -> None:
        self._waiters: dict[tuple[str, str, str], list[asyncio.Future[Any]]] = {}
        self._early_results: OrderedDict[tuple[str, str, str], tuple[Any, float]] = OrderedDict()
        self._timings: OrderedDict[tuple[str, str], DeliveryTiming] = OrderedDict()
        self._pending_by_agent: OrderedDict[str, dict[str, float]] = OrderedDict()
        self._pending_refusals: OrderedDict[tuple[str, str, str], tuple[Any, float]] = OrderedDict()
        self._retryable_failures: OrderedDict[tuple[str, str], float] = OrderedDict()
        self._max_completed = max_completed
        self._completed_ttl_s = completed_ttl_s
        self._early_result_ttl_s = early_result_ttl_s
        self._max_pending_agents = max_pending_agents
        self._pending_ttl_s = pending_ttl_s

    def mark_retryable_failure(self, agent_uuid: str, idempotency_key: str) -> None:
        key = (agent_uuid, idempotency_key)
        now = time.monotonic()
        self._retryable_failures[key] = now
        self._retryable_failures.move_to_end(key)
        while len(self._retryable_failures) > self._max_completed:
            self._retryable_failures.popitem(last=False)

    def had_retryable_failure(self, agent_uuid: str, idempotency_key: str) -> bool:
        key = (agent_uuid, idempotency_key)
        ts = self._retryable_failures.get(key)
        if ts is None:
            return False
        if time.monotonic() - ts > self._pending_ttl_s:
            self._retryable_failures.pop(key, None)
            return False
        return True

    def record_pending_refusal(
        self, agent_uuid: str, idempotency_key: str, content_digest: str, result: Any
    ) -> None:
        key = (agent_uuid, idempotency_key, content_digest)
        now = time.monotonic()
        self._pending_refusals[key] = (_normalize_waiter_result(result), now)
        self._pending_refusals.move_to_end(key)
        while len(self._pending_refusals) > self._max_completed:
            self._pending_refusals.popitem(last=False)

    def pop_pending_refusal(
        self, agent_uuid: str, idempotency_key: str, content_digest: str
    ) -> Any | None:
        entry = self._pending_refusals.pop((agent_uuid, idempotency_key, content_digest), None)
        if entry is None:
            return None
        res, ts = entry
        if time.monotonic() - ts > self._completed_ttl_s:
            return None
        return res

    def invalidate_early_result(
        self, agent_uuid: str, idempotency_key: str, content_digest: str
    ) -> None:
        self._early_results.pop((agent_uuid, idempotency_key, content_digest), None)
        self._pending_refusals.pop((agent_uuid, idempotency_key, content_digest), None)
        self._retryable_failures.pop((agent_uuid, idempotency_key), None)

    def mark_pending(self, agent_uuid: str, idempotency_key: str) -> None:
        now = time.monotonic()
        keys = self._pending_by_agent.get(agent_uuid)
        if keys is None:
            keys = {}
            self._pending_by_agent[agent_uuid] = keys
        keys[idempotency_key] = now
        self._pending_by_agent.move_to_end(agent_uuid)
        self._prune_pending(now)

    def clear_pending(self, agent_uuid: str, idempotency_key: str) -> None:
        keys = self._pending_by_agent.get(agent_uuid)
        if not keys:
            return
        keys.pop(idempotency_key, None)
        if not keys:
            self._pending_by_agent.pop(agent_uuid, None)

    def clear_agent_pending(self, agent_uuid: str) -> None:
        self._pending_by_agent.pop(agent_uuid, None)

    def has_other_pending(
        self, agent_uuid: str, *, exclude_key: str | None = None
    ) -> bool:
        now = time.monotonic()
        self._prune_pending(now)
        keys = self._pending_by_agent.get(agent_uuid)
        if not keys:
            return False
        return any(k != exclude_key for k in keys)

    def _prune_pending(self, now: float) -> None:
        stale_agents: list[str] = []
        for aid, keys in self._pending_by_agent.items():
            expired = [k for k, ts in keys.items() if now - ts > self._pending_ttl_s]
            for k in expired:
                keys.pop(k, None)
            if not keys:
                stale_agents.append(aid)
        for aid in stale_agents:
            self._pending_by_agent.pop(aid, None)
        while len(self._pending_by_agent) > self._max_pending_agents:
            self._pending_by_agent.popitem(last=False)

    def register(
        self, agent_uuid: str, idempotency_key: str, content_digest: str
    ) -> asyncio.Future[Any]:
        key = (agent_uuid, idempotency_key, content_digest)
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        self._waiters.setdefault(key, []).append(fut)
        return fut

    def unregister(
        self,
        agent_uuid: str,
        idempotency_key: str,
        content_digest: str,
        fut: asyncio.Future[Any],
    ) -> None:
        key = (agent_uuid, idempotency_key, content_digest)
        waiters = self._waiters.get(key)
        if not waiters:
            return
        try:
            waiters.remove(fut)
        except ValueError:
            pass
        if not waiters:
            self._waiters.pop(key, None)

    def complete(
        self, agent_uuid: str, idempotency_key: str, content_digest: str, result: Any
    ) -> int:
        """Resolve all waiting callers for ``(agent_uuid, idempotency_key, content_digest)``."""
        key = (agent_uuid, idempotency_key, content_digest)
        self.clear_pending(agent_uuid, idempotency_key)
        self._pending_refusals.pop(key, None)
        self._retryable_failures.pop((agent_uuid, idempotency_key), None)
        normalized = _normalize_waiter_result(result)
        now = time.monotonic()
        self._early_results[key] = (normalized, now)
        self._early_results.move_to_end(key)
        self._prune_early_results(now)
        waiters = self._waiters.pop(key, None) or []
        delivered = 0
        for fut in waiters:
            if not fut.done():
                fut.set_result(normalized)
                delivered += 1
        return delivered

    def get_recent_result(
        self, agent_uuid: str, idempotency_key: str, content_digest: str
    ) -> Any | None:
        """Return a recently completed terminal result for exact content match."""
        key = (agent_uuid, idempotency_key, content_digest)
        entry = self._early_results.get(key)
        if entry is None:
            return None
        result, recorded_at = entry
        if time.monotonic() - recorded_at > self._early_result_ttl_s:
            self._early_results.pop(key, None)
            return None
        return result

    def _prune_early_results(self, now: float) -> None:
        while self._early_results:
            oldest_key, (_, recorded_at) = next(iter(self._early_results.items()))
            if (
                len(self._early_results) > self._max_completed
                or now - recorded_at > self._early_result_ttl_s
            ):
                self._early_results.pop(oldest_key, None)
            else:
                break

    def record_timing(
        self,
        agent_uuid: str,
        idempotency_key: str,
        *,
        received_at: str,
        intake_delay_ms: int,
        late: bool,
    ) -> None:
        key = (agent_uuid, idempotency_key)
        now = time.monotonic()
        self._timings[key] = DeliveryTiming(
            received_at=received_at,
            intake_delay_ms=intake_delay_ms,
            late=late,
            recorded_monotonic=now,
        )
        self._timings.move_to_end(key)
        self._prune_timings(now)

    def get_timing(self, agent_uuid: str, idempotency_key: str) -> DeliveryTiming | None:
        key = (agent_uuid, idempotency_key)
        entry = self._timings.get(key)
        if entry is None:
            return None
        if time.monotonic() - entry.recorded_monotonic > self._completed_ttl_s:
            self._timings.pop(key, None)
            return None
        return entry

    def _prune_timings(self, now: float) -> None:
        while self._timings:
            oldest_key, oldest_val = next(iter(self._timings.items()))
            if (
                len(self._timings) > self._max_completed
                or now - oldest_val.recorded_monotonic > self._completed_ttl_s
            ):
                self._timings.pop(oldest_key, None)
            else:
                break

    def clear(self) -> None:
        for waiters in self._waiters.values():
            for fut in waiters:
                if not fut.done():
                    fut.cancel()
        self._waiters.clear()
        self._early_results.clear()
        self._timings.clear()
        self._pending_by_agent.clear()
        self._pending_refusals.clear()
        self._retryable_failures.clear()


_registry = DeliveryWaiterRegistry()


def get_delivery_registry() -> DeliveryWaiterRegistry:
    return _registry


# ---------------------------------------------------------------------------
# Internal intake authentication & untrusted-caller guard
# ---------------------------------------------------------------------------


def has_intake_delivery_markers(headers: Mapping[str, Any] | None, arguments: Any) -> bool:
    """True when request carries internal intake headers or ``delivery_grant``."""
    if headers is not None:
        for key in headers.keys():
            if str(key).lower() in _INTAKE_HEADERS:
                return True
    return contains_delivery_grant(arguments)


def is_authenticated_internal_intake(
    headers: Mapping[str, Any] | None,
    *,
    agent_grant: Any = None,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Verify that a REST request came from the authenticated local BEAM intake.

    Fail-closed:
    - Per-agent tokens (``agent_grant is not None``) can NEVER act as internal intake.
    - Requires a configured non-empty ``LEASE_PLANE_BEARER_TOKEN``.
    - Requires ``X-Unitares-Intake-Bearer`` matching ``LEASE_PLANE_BEARER_TOKEN``
      in constant time via ``hmac.compare_digest``. Loopback IP bypass never
      satisfies this check.
    """
    if agent_grant is not None or headers is None:
        return False
    env = os.environ if environ is None else environ
    expected = (env.get("LEASE_PLANE_BEARER_TOKEN") or "").strip()
    if not expected:
        return False
    presented = None
    for key, value in headers.items():
        if str(key).lower() == INTERNAL_INTAKE_BEARER_HEADER:
            presented = str(value).strip()
            break
    if not presented:
        return False
    return hmac.compare_digest(presented.encode("utf-8"), expected.encode("utf-8"))


def make_grant_error_reply(
    message: str,
    *,
    error_code: str,
    error_category: str = "authorization_error",
    reason: str | None = None,
) -> list[TextContent]:
    """Build a canonical tool-level error response for delivery grant failures."""
    from src.mcp_handlers.utils import error_response

    return [
        error_response(
            message,
            error_code=error_code,
            error_category=error_category,
            details={"error_type": reason or error_code.lower()},
        )
    ]


def prepare_authenticated_intake_delivery(
    *,
    tool_name: str,
    arguments: MutableMapping[str, Any],
    now: float | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[IntakeDeliveryContext | None, list[TextContent] | None]:
    """Validate an already-authenticated internal intake delivery request.

    Returns ``(delivery_ctx, None)`` to continue through live PG identity and
    check-in execution, or ``(None, error_reply)`` to refuse fail-closed.
    """
    if not is_checkin_tool(tool_name):
        strip_delivery_grant(arguments)
        return None, make_grant_error_reply(
            "Internal check-in intake delivery is only valid for process_agent_update",
            error_code="DELIVERY_GRANT_FORBIDDEN",
            reason="delivery_grant_wrong_tool",
        )

    receipt_only = arguments.get("receipt_only") is True
    had_grant = contains_delivery_grant(arguments)
    raw_grant = strip_delivery_grant(arguments)

    if not had_grant:
        # Stage 0 compatibility: authenticated intake item without a Stage 2 grant.
        return IntakeDeliveryContext(claims=None, receipt_only=receipt_only), None

    if raw_grant is None:
        return None, make_grant_error_reply(
            "Check-in delivery grant rejected (grant_null_or_nested_only)",
            error_code="INVALID_DELIVERY_GRANT",
            reason="grant_null_or_nested_only",
        )

    verification = verify_delivery_grant(
        raw_grant, arguments=arguments, now=now, environ=environ
    )
    if not verification.ok:
        if (
            receipt_only
            and verification.error_code == "DELIVERY_GRANT_EXPIRED"
            and verification.claims is not None
        ):
            # Signature, audience, idempotency_key, and content_digest all verified;
            # allow read-only receipt_only lookup to proceed through live PG identity
            # verification so Forwarder can confirm not_found/found before parking.
            return (
                IntakeDeliveryContext(
                    claims=verification.claims,
                    receipt_only=True,
                    grant_expired_on_lookup=True,
                ),
                None,
            )

        code = verification.error_code or "INVALID_DELIVERY_GRANT"
        msg = (
            "Check-in delivery grant expired before delivery"
            if code == "DELIVERY_GRANT_EXPIRED"
            else f"Check-in delivery grant rejected ({verification.reason or 'invalid'})"
        )
        err_reply = make_grant_error_reply(
            msg,
            error_code=code,
            error_category=verification.error_category or "authorization_error",
            reason=verification.reason,
        )
        if verification.claims is not None and not receipt_only:
            # Record pending refusal without waking waiter or clearing pending yet:
            # BEAM Forwarder runs §4.4 receipt_only lookup first to check whether
            # an earlier in-time attempt already landed before parking.
            _registry.record_pending_refusal(
                verification.claims.agent_uuid,
                verification.claims.idempotency_key,
                verification.claims.content_digest,
                err_reply,
            )
        return None, err_reply

    claims = verification.claims
    assert claims is not None

    # Defense-in-depth v0 UDS substrate exclusion ONLY when the substrate claims
    # table has actually loaded in this process. Before startup warmup finishes,
    # defer to verify_live_pg_agent_lifecycle so legitimate non-substrate items
    # are never falsely parked during the 2 s post-restart warmup window, and PG
    # unreachability returns retryable REGISTRY_UNAVAILABLE.
    from src.substrate.verification import (
        known_substrate_claimed,
        substrate_claims_loaded,
    )

    if substrate_claims_loaded() and known_substrate_claimed(claims.agent_uuid):
        err_reply = make_grant_error_reply(
            "UDS substrate-claimed residents are excluded from check-in intake delivery in v0",
            error_code="DELIVERY_GRANT_SUBSTRATE_EXCLUDED",
            reason="substrate_resident_excluded",
        )
        if not receipt_only:
            _registry.complete(
                claims.agent_uuid,
                claims.idempotency_key,
                claims.content_digest,
                err_reply,
            )
        return None, err_reply

    return IntakeDeliveryContext(claims=claims, receipt_only=receipt_only), None


async def verify_live_pg_agent_lifecycle(
    agent_uuid: str,
    *,
    arguments: Mapping[str, Any] | None = None,
    receipt_only: bool = False,
) -> list[TextContent] | None:
    """Mandatory live PostgreSQL re-validation at delivery time.

    Delivery grants are arrival evidence ONLY, never acceptance. Even when the
    agent's metadata or session binding is cached in memory/Redis as active,
    delivery re-reads live identity/agent lifecycle, substrate claims, and (for
    non-keyed sessions without a verified continuity token) live session rows
    through the owning DB/substrate APIs so an out-of-band pause, archive,
    deletion, session revocation, or substrate enrollment mid-outage is always
    enforced, and a PG outage returns retryable ``REGISTRY_UNAVAILABLE`` so
    BEAM retries instead of assessing on grant signature alone.

    On ``receipt_only=True`` lookups, pause/archive/substrate refusals are
    skipped (so paused/archived agents can still confirm an already-accepted
    checkpoint), while non-keyed session revocation still returns
    ``AUTHENTICATION_FAILED`` matching delivery so BEAM parks cleanly.
    """
    try:
        from src.db import get_db
        from src.substrate.verification import fetch_substrate_claim

        db = get_db()
        substrate_claim = None if receipt_only else await fetch_substrate_claim(agent_uuid)
        identity = None if receipt_only else await db.get_identity(agent_uuid)
        agent_row = None if receipt_only else await db.get_agent(agent_uuid)

        session_rec = None
        check_non_keyed_session = False
        if arguments is not None:
            raw_token = arguments.get("continuity_token")
            token_proves_agent = False
            if isinstance(raw_token, str) and raw_token.strip():
                from src.mcp_handlers.identity.session import proven_token_agent_uuid

                token_proves_agent = (
                    proven_token_agent_uuid(
                        raw_token.strip(), route="checkin_intake_delivery"
                    )
                    == agent_uuid
                )
            csid = arguments.get("client_session_id")
            if not token_proves_agent and isinstance(csid, str) and csid.strip():
                from src.mcp_handlers.identity import stable_session

                if not stable_session.verifies_for(csid.strip(), agent_uuid):
                    check_non_keyed_session = True
                    session_rec = await db.get_session(csid.strip())
    except Exception as exc:
        logger.warning(
            "Delivery live PG lifecycle check failed for %s: %s",
            agent_uuid[:12],
            type(exc).__name__,
        )
        return make_grant_error_reply(
            "Could not verify live agent lifecycle state in PostgreSQL; retry delivery",
            error_code="REGISTRY_UNAVAILABLE",
            error_category="system_error",
            reason="live_pg_lifecycle_unavailable",
        )

    if not receipt_only:
        if identity is None and agent_row is None:
            return make_grant_error_reply(
                "Agent identity no longer exists in PostgreSQL",
                error_code="AGENT_DELETED",
                error_category="state_error",
                reason="agent_deleted",
            )

        if substrate_claim is not None:
            return make_grant_error_reply(
                "UDS substrate-claimed residents are excluded from check-in intake delivery in v0",
                error_code="DELIVERY_GRANT_SUBSTRATE_EXCLUDED",
                error_category="authorization_error",
                reason="substrate_resident_excluded",
            )

        statuses = {
            str(val).lower()
            for val in (
                getattr(identity, "status", None) if identity is not None else None,
                agent_row.get("status") if isinstance(agent_row, dict) else None,
            )
            if val
        }
        if "deleted" in statuses:
            return make_grant_error_reply(
                "Agent is deleted in PostgreSQL; queued check-in refused at delivery",
                error_code="AGENT_DELETED",
                error_category="state_error",
                reason="agent_deleted",
            )
        if "archived" in statuses:
            from src.mcp_handlers.utils import error_response

            return [
                error_response(
                    "Agent is archived in PostgreSQL; queued check-in refused at delivery",
                    error_code="AGENT_ARCHIVED",
                    error_category="state_error",
                    details={
                        "agent_id": agent_uuid[:12],
                        "status": "archived",
                        "reason": "agent_archived",
                    },
                    recovery={
                        "action": "Resume the agent identity or start a new session before checking in.",
                        "related_tools": ["identity", "onboard", "start_session"],
                    },
                )
            ]
        if "paused" in statuses:
            # Maintain parity with direct path (phases.py:478-496): auto-expire stale
            # pauses, record paused refusal, and emit full recovery guidance.
            auto_expired = False
            meta = None
            try:
                from src.agent_metadata_persistence import load_agent_metadata_from_postgres
                from src.mcp_handlers.support.pause_ttl import maybe_auto_expire_pause_async

                meta = await load_agent_metadata_from_postgres(agent_uuid)
                if meta is not None:
                    auto_expired = await maybe_auto_expire_pause_async(agent_uuid, meta)
            except Exception as exc:
                logger.debug("Delivery pause auto-expire check skipped: %s", type(exc).__name__)
            if not auto_expired:
                from src.mcp_handlers.utils import error_response

                recovery = None
                paused_at = None
                if meta is not None:
                    try:
                        from src.mcp_handlers.support.pause_ttl import (
                            paused_refusal_recovery,
                            record_paused_refusal,
                        )

                        record_paused_refusal(agent_uuid, meta, "check_in")
                        paused_at = getattr(meta, "paused_at", None)
                        recovery = paused_refusal_recovery(meta, agent_uuid)
                    except Exception:
                        recovery = None
                return [
                    error_response(
                        "Agent is paused - check-ins and new shared-memory entries are refused",
                        error_code="AGENT_PAUSED",
                        error_category="state_error",
                        details={
                            "agent_id": agent_uuid[:12],
                            "paused_at": paused_at,
                            "status": "paused",
                            "reason": "agent_paused",
                        },
                        recovery=recovery
                        or {
                            "action": "Resolve the pause via self_recovery or dialectic review before retrying.",
                            "related_tools": ["self_recovery", "dialectic", "identity"],
                        },
                    )
                ]

    if check_non_keyed_session:
        now_utc = datetime.now(timezone.utc)
        if session_rec is None or not bool(getattr(session_rec, "is_active", False)):
            return make_grant_error_reply(
                "Session binding is no longer active in PostgreSQL",
                error_code="AUTHENTICATION_FAILED",
                error_category="authorization_error",
                reason="session_revoked_in_postgres",
            )
        expires_at = getattr(session_rec, "expires_at", None)
        if isinstance(expires_at, datetime):
            exp_utc = (
                expires_at
                if expires_at.tzinfo is not None
                else expires_at.replace(tzinfo=timezone.utc)
            )
            if exp_utc <= now_utc:
                return make_grant_error_reply(
                    "Session binding expired in PostgreSQL",
                    error_code="AUTHENTICATION_FAILED",
                    error_category="authorization_error",
                    reason="session_expired_in_postgres",
                )
        if str(getattr(session_rec, "agent_id", "")) != agent_uuid:
            return make_grant_error_reply(
                "Live PostgreSQL session binding belongs to a different identity",
                error_code="DELIVERY_GRANT_IDENTITY_MISMATCH",
                error_category="authorization_error",
                reason="session_rebound_in_postgres",
            )
    return None


# ---------------------------------------------------------------------------
# §7.1 delivery timing annotation & waiter completion
# ---------------------------------------------------------------------------


def _extract_reply_dict(result: Any) -> tuple[dict[str, Any] | None, str]:
    if isinstance(result, dict):
        return result, "dict"
    if isinstance(result, (list, tuple)) and len(result) == 1 and hasattr(result[0], "text"):
        try:
            parsed = json.loads(result[0].text)
            if isinstance(parsed, dict):
                return parsed, "text_content"
        except Exception:
            return None, "other"
    return None, "other"


def _rewrite_reply_dict(result: Any, kind: str, payload: dict[str, Any]) -> Any:
    if kind == "dict":
        return payload
    if kind == "text_content":
        encoded = json.dumps(payload, ensure_ascii=False)
        item = result[0]
        if hasattr(item, "model_copy"):
            return [item.model_copy(update={"text": encoded})]
        return [TextContent(type="text", text=encoded)]
    return result


def _normalize_waiter_result(result: Any) -> Any:
    """Always deliver Sequence[TextContent] to waiters so both MCP and REST callers match."""
    if isinstance(result, dict):
        return [TextContent(type="text", text=json.dumps(result, ensure_ascii=False))]
    return result


def is_terminal_delivery_reply(result: Any) -> bool:
    """Whether a delivery reply is terminal (should wake waiting ingress callers).

    Retryable dependency/transport/DB errors return False so waiting callers
    continue waiting for BEAM retries until the 5 s deadline, rather than
    seeing a transient DB error early.
    """
    payload, _kind = _extract_reply_dict(result)
    if payload is None:
        return False

    checkpoint = payload.get("checkpoint")
    if (
        isinstance(checkpoint, dict)
        and checkpoint.get("status") == "accepted"
        and isinstance(checkpoint.get("checkpoint_id"), str)
        and checkpoint["checkpoint_id"]
    ):
        return True

    error_code = payload.get("error_code")
    if isinstance(error_code, str) and error_code in _RETRYABLE_ERROR_CODES:
        return False

    if payload.get("error_type") == "unexpected_error":
        return False

    error_text = payload.get("error")
    if isinstance(error_text, str) and error_text.startswith("Error executing tool "):
        return False

    if payload.get("status") == "identity_required":
        surface = payload.get("surface_context")
        if isinstance(surface, dict):
            if surface.get("identity_resolution_failure") in _RETRYABLE_IDENTITY_FAILURES:
                return False
            resume_reason = surface.get("resume_rejected_reason")
            if resume_reason in _RETRYABLE_RESUME_REASONS:
                return False
            # Match Elixir Forwarder: ambiguous session-store refusals retry up
            # to max_refusals before parking, so do not wake waiters prematurely.
            if resume_reason in {"stable_session_id_rejected", "resume_failed", None}:
                return False
        else:
            return False
        return True

    # Any other structured refusal/error or non-checkpoint success is terminal (parks in Elixir).
    return bool(
        error_code
        or payload.get("error_type")
        or payload.get("refused") is True
        or payload.get("success") is False
        or payload.get("success") is True
    )


def finalize_intake_delivery_reply(
    result: Any,
    *,
    delivery_ctx: IntakeDeliveryContext,
    delivered_at: datetime | None = None,
    resolved_agent_id: str | None = None,
    idempotency_key: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> Any:
    """Annotate a delivered check-in reply per §7.1 and wake any waiting caller."""
    claims = delivery_ctx.claims
    if delivery_ctx.receipt_only:
        enriched = enrich_receipt_only_reply(
            result,
            agent_uuid=resolved_agent_id or (claims.agent_uuid if claims else None),
            idempotency_key=idempotency_key or (claims.idempotency_key if claims else None),
        )
        # §4.4: BEAM Forwarder follows any refusal with a receipt_only lookup.
        # Resolve the waiting caller and clear pending tracking ONLY once this
        # lookup settles whether an earlier attempt already landed.
        if claims is not None:
            l_payload, _ = _extract_reply_dict(enriched)
            if isinstance(l_payload, dict):
                l_ckpt = l_payload.get("checkpoint")
                l_found = (
                    l_payload.get("receipt_only") is True
                    and l_payload.get("success") is True
                    and isinstance(l_ckpt, dict)
                    and l_ckpt.get("status") == "accepted"
                    and bool(l_ckpt.get("checkpoint_id"))
                )
                l_code = l_payload.get("error_code")
                if l_found:
                    _registry.complete(
                        claims.agent_uuid,
                        claims.idempotency_key,
                        claims.content_digest,
                        enriched,
                    )
                elif l_payload.get("receipt_only") is True and l_code == "CHECKPOINT_KEY_CONFLICT":
                    _registry.complete(
                        claims.agent_uuid,
                        claims.idempotency_key,
                        claims.content_digest,
                        enriched,
                    )
                elif (
                    l_payload.get("receipt_only") is True
                    and l_code == "CHECKPOINT_NOT_FOUND"
                    and not _registry.had_retryable_failure(
                        claims.agent_uuid, claims.idempotency_key
                    )
                ):
                    pending_refusal = _registry.pop_pending_refusal(
                        claims.agent_uuid,
                        claims.idempotency_key,
                        claims.content_digest,
                    )
                    if pending_refusal is not None:
                        _registry.complete(
                            claims.agent_uuid,
                            claims.idempotency_key,
                            claims.content_digest,
                            pending_refusal,
                        )
        return enriched

    if claims is None:
        return result

    now_dt = delivered_at or datetime.now(timezone.utc)
    try:
        received_dt = datetime.fromisoformat(claims.received_at)
        delay_ms = max(0, int((now_dt - received_dt).total_seconds() * 1000))
    except Exception:
        delay_ms = 0
    deadline = handoff_deadline_ms(environ)
    is_late = delay_ms > deadline

    payload, kind = _extract_reply_dict(result)
    annotated = result
    accepted = False
    if payload is not None:
        checkpoint = payload.get("checkpoint")
        accepted = (
            isinstance(checkpoint, dict)
            and checkpoint.get("status") == "accepted"
            and bool(checkpoint.get("checkpoint_id"))
        )
        if accepted or payload.get("success") is True:
            updated = dict(payload)
            updated["received_at"] = claims.received_at
            updated["intake_delay_ms"] = delay_ms
            updated["late"] = is_late
            annotated = _rewrite_reply_dict(result, kind, updated)
            if accepted:
                _registry.record_timing(
                    claims.agent_uuid,
                    claims.idempotency_key,
                    received_at=claims.received_at,
                    intake_delay_ms=delay_ms,
                    late=is_late,
                )

    if accepted:
        _registry.complete(
            claims.agent_uuid,
            claims.idempotency_key,
            claims.content_digest,
            annotated,
        )
    elif is_terminal_delivery_reply(annotated):
        # Hold refusal until BEAM Forwarder finishes its §4.4 receipt_only lookup
        # so an earlier landed attempt is never masked by a later refusal, and
        # pending queue tracking stays armed while Forwarder may still retry.
        _registry.record_pending_refusal(
            claims.agent_uuid,
            claims.idempotency_key,
            claims.content_digest,
            annotated,
        )
    else:
        _registry.mark_retryable_failure(claims.agent_uuid, claims.idempotency_key)

    return annotated


def enrich_receipt_only_reply(
    result: Any,
    *,
    agent_uuid: str | None,
    idempotency_key: str | None,
) -> Any:
    """Attach recorded §7.1 delivery timing to a ``receipt_only`` checkpoint lookup."""
    if not agent_uuid or not idempotency_key:
        return result
    timing = _registry.get_timing(agent_uuid, idempotency_key)
    if timing is None:
        return result
    payload, kind = _extract_reply_dict(result)
    if payload is None or payload.get("success") is not True:
        return result
    checkpoint = payload.get("checkpoint")
    if not isinstance(checkpoint, dict) or checkpoint.get("status") != "accepted":
        return result
    updated = dict(payload)
    updated.setdefault("received_at", timing.received_at)
    updated.setdefault("intake_delay_ms", timing.intake_delay_ms)
    updated.setdefault("late", timing.late)
    return _rewrite_reply_dict(result, kind, updated)


# ---------------------------------------------------------------------------
# Pre-DB-wait identity resolution (ZERO PostgreSQL waits)
# ---------------------------------------------------------------------------


_SESSION_UNBOUND_TOMBSTONE_UUID = "00000000-0000-0000-0000-000000000000"


def _extract_cached_agent_uuid(entry: Any) -> str | None:
    """Extract a non-tombstone agent UUID from an in-process or Redis session entry."""
    if not isinstance(entry, Mapping):
        return None
    if entry.get("tombstone") is True:
        return None
    for key in ("agent_uuid", "bound_agent_id", "agent_id"):
        val = entry.get(key)
        if isinstance(val, str):
            text = val.strip()
            if text and text != _SESSION_UNBOUND_TOMBSTONE_UUID:
                return text
    return None


async def _lookup_session_cache_without_pg(session_key: str) -> str | None:
    """Resolve ``session_key`` strictly WITHOUT querying PostgreSQL.

    Safe both before and after PR #3760 (where ``SessionCache.get()`` queries
    PostgreSQL first and fails closed on PG stalls):
    1. L1 in-process identity cache (``get_session_identities()``) — zero I/O,
       works even when Redis is disabled.
    2. Process-local ``session_cache`` L1 caches when present (PR #3760's
       ``get_in_memory_fallback`` with TTL enforcement and
       ``get_observed_pg_binding``) — zero PG / zero Redis I/O.
    3. Optional Redis-only peek (``SessionCache.get_redis_only`` when present,
       else bounded direct ``get_redis()`` read of ``session:<key>``) — zero PG I/O.

    Delivery always re-validates the binding against live PostgreSQL before
    assessment; this non-PG cache peek is used strictly for pre-DB-wait
    queue partitioning and delivery-grant arrival evidence.
    """
    if not session_key or not isinstance(session_key, str):
        return None

    # 1. L1 in-process identity cache (zero I/O, works when Redis is disabled).
    try:
        from src.mcp_handlers.identity.shared import get_session_identities

        identities = get_session_identities()
        if isinstance(identities, Mapping):
            aid = _extract_cached_agent_uuid(identities.get(session_key))
            if aid:
                return aid
    except Exception as exc:
        logger.debug("Pre-DB L1 session identity lookup skipped: %s", type(exc).__name__)

    # 2. Process-local SessionCache L1 caches (PR #3760: TTL-checked fallback
    #    and observed PG row coordinates; zero PG / zero Redis I/O).
    try:
        from src.cache import session_cache as session_cache_mod

        get_fallback = getattr(session_cache_mod, "get_in_memory_fallback", None)
        if callable(get_fallback):
            aid = _extract_cached_agent_uuid(get_fallback(session_key))
            if aid:
                return aid

        get_observed = getattr(session_cache_mod, "get_observed_pg_binding", None)
        if callable(get_observed):
            obs = get_observed(session_key)
            if (
                isinstance(obs, tuple)
                and len(obs) >= 1
                and isinstance(obs[0], str)
                and obs[0].strip()
                and obs[0].strip() != _SESSION_UNBOUND_TOMBSTONE_UUID
            ):
                return obs[0].strip()
    except Exception as exc:
        logger.debug("Pre-DB SessionCache L1 lookup skipped: %s", type(exc).__name__)

    # 3. Optional Redis-only peek (never calls SessionCache.get(), which #3760
    #    routes to PostgreSQL first).
    try:
        from src.cache import get_session_cache
        from src.cache.session_cache import SESSION_PREFIX

        cache = get_session_cache()
        get_redis_only = getattr(cache, "get_redis_only", None)
        if callable(get_redis_only):
            binding = await asyncio.wait_for(
                get_redis_only(session_key, timeout=_REDIS_LOOKUP_TIMEOUT_S),
                timeout=_REDIS_LOOKUP_TIMEOUT_S,
            )
            aid = _extract_cached_agent_uuid(binding)
            if aid:
                return aid
            return None

        from src.cache.redis_client import get_redis

        redis = await asyncio.wait_for(get_redis(), timeout=_REDIS_LOOKUP_TIMEOUT_S)
        if redis is not None:
            raw = await asyncio.wait_for(
                redis.get(f"{SESSION_PREFIX}{session_key}"),
                timeout=_REDIS_LOOKUP_TIMEOUT_S,
            )
            if raw:
                parsed = (
                    json.loads(raw)
                    if isinstance(raw, (str, bytes, bytearray))
                    else raw
                )
                aid = _extract_cached_agent_uuid(parsed)
                if aid:
                    return aid
    except Exception as exc:
        logger.debug("Pre-DB Redis-only session lookup skipped: %s", type(exc).__name__)

    return None


async def resolve_caller_without_pg(
    arguments: Mapping[str, Any],
    *,
    signals: Any = None,
    csid_transport_injected: bool = False,
    csid_injected_source: str | None = None,
    agent_scope: str | None = None,
) -> tuple[str, str, str | None] | None:
    """Identify caller from in-request proof / Redis / memory with ZERO PG waits.

    Returns ``(agent_uuid, proof_origin, canonical_csid_or_none)`` or ``None``
    (caller must take the direct Python path).

    Hard v0 exclusions (return ``None``):
    - Any UDS connection (``signals.transport == "uds"`` or ``signals.peer_pid`` set).
    - Any identity with ``known_substrate_claimed(agent_uuid) == True``.
    - Transport-injected (IP:UA pin / fingerprint) or ``x_client_id``-only bindings
      without a verified ``continuity_token`` (prevents tier laundering and sibling
      BEAM FIFO queue poisoning).
    - Inferred session key shapes (``oauth:*``, ``IP:ua6``, ``ua:*``, ``stdio:*``),
      disallowed bare OAuth keys, or refused legacy ``agent-{uuid12}`` keys.
    - Invalid/expired ``continuity_token``, conflicting token vs session binding,
      or per-agent token scope mismatch.
    - Cold/unverified callers that require PostgreSQL to verify identity.
    """
    if signals is not None and (
        getattr(signals, "transport", None) == "uds"
        or getattr(signals, "peer_pid", None) is not None
    ):
        return None

    token_uuid: str | None = None
    raw_token = arguments.get("continuity_token")
    if isinstance(raw_token, str) and raw_token.strip():
        from src.mcp_handlers.identity.session import proven_token_agent_uuid

        token_uuid = proven_token_agent_uuid(
            raw_token.strip(), route="checkin_intake_handoff"
        )
        if not token_uuid:
            # Caller explicitly presented a token that did not verify; let direct
            # path run normal refusal rather than downgrading to another signal.
            return None

    # Do not hand off transport-injected IP:UA pins or medium-tier X-Client-Id
    # signals unless backed by a verified continuity_token.
    if not token_uuid and (
        csid_transport_injected or csid_injected_source == "x_client_id"
    ):
        return None

    from src.mcp_handlers.identity import stable_session
    from src.mcp_handlers.identity.credential_issuance import is_inferred_session_key
    from src.mcp_handlers.identity.session import (
        normalize_client_session_id,
        normalize_pin_model_type,
        oauth_bare_key_disallowed,
    )

    session_uuid: str | None = None
    canonical_csid: str | None = None
    explicit_csid = normalize_client_session_id(arguments.get("client_session_id"))
    if explicit_csid:
        if (
            is_inferred_session_key(explicit_csid)
            or oauth_bare_key_disallowed(explicit_csid)
            or stable_session.legacy_refused(explicit_csid)
        ):
            if not token_uuid:
                return None
        else:
            # Match derive_session_key model-family scoping (including User-Agent
            # inference when model_type is omitted) for non-agent- CSIDs.
            if not explicit_csid.startswith("agent-"):
                explicit_model = normalize_pin_model_type(
                    arguments.get("model_type"),
                    getattr(signals, "user_agent", None) if signals is not None else None,
                )
                if explicit_model and not explicit_csid.endswith(f":{explicit_model}"):
                    # Non-agent CSIDs scoped by model_type or User-Agent would resolve
                    # differently on BEAM HTTP replay (which does not forward caller UA);
                    # fall back honestly to direct execution to avoid cross-model bleed.
                    return None
            canonical_csid = explicit_csid
    elif signals is not None:
        # Only caller-asserted X-Session-ID is eligible without explicit
        # client_session_id / continuity_token. Header-only Mcp-Session-Id is
        # shared by subagents and marked `server_inferred` by strict identity
        # middleware (identity_step.py:891), so it MUST route directly instead
        # of being promoted into an explicit client_session_id on delivery.
        mcp_sid = getattr(signals, "mcp_session_id", None)
        x_sid = getattr(signals, "x_session_id", None)
        if isinstance(mcp_sid, str) and mcp_sid.strip():
            if not token_uuid:
                return None
        elif isinstance(x_sid, str) and x_sid.strip():
            norm_x = normalize_client_session_id(x_sid)
            if (
                norm_x
                and not is_inferred_session_key(norm_x)
                and not oauth_bare_key_disallowed(norm_x)
                and not stable_session.legacy_refused(norm_x)
            ):
                canonical_csid = norm_x

        # Converting a header-derived non-agent X-Session-ID into an explicit
        # `client_session_id` on BEAM replay would cause `derive_session_key`
        # (session.py:1261) to append `:{model_family}` whenever `model_type` is
        # present in arguments. Route directly so original derivation holds.
        if canonical_csid and not canonical_csid.startswith("agent-"):
            arg_model = normalize_pin_model_type(arguments.get("model_type"), None)
            if arg_model and not canonical_csid.endswith(f":{arg_model}"):
                return None

    if canonical_csid:
        session_uuid = await _lookup_session_cache_without_pg(canonical_csid)

    if token_uuid and session_uuid and token_uuid != session_uuid:
        # Conflicting proofs — never guess; let direct path refuse/resolve.
        return None

    agent_uuid = token_uuid or session_uuid
    if not agent_uuid:
        return None
    proof_origin = "continuity_token" if token_uuid else "session_cache"

    if agent_scope is not None and agent_uuid != agent_scope:
        return None

    from src.substrate.verification import known_substrate_claimed

    if known_substrate_claimed(agent_uuid):
        return None

    return agent_uuid, proof_origin, canonical_csid


# ---------------------------------------------------------------------------
# BEAM HTTP submit & §4.5 pending receipt
# ---------------------------------------------------------------------------


def _submit_to_beam(
    *,
    queue_key: str,
    arguments: Mapping[str, Any],
    delivery_grant: str,
    received_at: str,
    environ: Mapping[str, str] | None = None,
) -> tuple[int | None, dict[str, Any] | None, str | None]:
    """Synchronously POST one check-in to BEAM ``/v1/checkin-intake/submit``.

    Returns ``(http_status, decoded_dict, error_reason)``.
    """
    env = os.environ if environ is None else environ
    bearer = (env.get("LEASE_PLANE_BEARER_TOKEN") or "").strip()
    if not bearer:
        return None, None, "lease_plane_bearer_unset"

    base = (env.get("LEASE_PLANE_BASE_URL") or "http://127.0.0.1:8788").strip()
    url = urlsplit(base)
    conn_cls = (
        http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    )
    payload = {
        "queue_key": queue_key,
        "arguments": dict(arguments),
        "delivery_grant": delivery_grant,
        "received_at": received_at,
    }
    encoded = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    conn = conn_cls(url.hostname or "127.0.0.1", url.port, timeout=_SUBMIT_TIMEOUT_S)
    try:
        conn.request(
            "POST",
            url.path.rstrip("/") + _SUBMIT_PATH,
            body=encoded,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {bearer}",
                "Connection": "close",
            },
        )
        resp = conn.getresponse()
        raw = resp.read()
        status = resp.status
        try:
            decoded = json.loads(raw) if raw else None
        except ValueError:
            decoded = None
        return status, decoded if isinstance(decoded, dict) else None, None
    except Exception as exc:
        return None, None, type(exc).__name__
    finally:
        conn.close()


def build_accepted_pending_receipt(
    *,
    intake_id: str,
    idempotency_key: str,
    received_at: str,
    deadline_ms: int,
    tool_name: str = "process_agent_update",
) -> list[TextContent]:
    """Build the explicit §4.5 pending receipt returned after durable BEAM sync."""
    poll_tool = tool_name if is_checkin_tool(tool_name) else "process_agent_update"
    payload = {
        "success": True,
        "status": "accepted_pending",
        "intake_id": intake_id,
        "idempotency_key": idempotency_key,
        "received_at": received_at,
        "deadline_ms": deadline_ms,
        "stored": True,
        "accepted_by_server": "not_yet_known",
        "verdict": None,
        "risk_score": None,
        "prediction_id": None,
        "message": (
            f"Check-in stored durably in intake; assessment did not finish within "
            f"{deadline_ms} ms. Identity and admission checks may still refuse it, "
            "and no verdict, risk_score, or prediction_id exists yet. Poll with "
            f"{poll_tool}(receipt_only=True, idempotency_key=..., plus "
            "the original submitted check-in fields) to inspect the recorded outcome."
        ),
        "receipt_notices": [
            "The check-in report is stored durably in the check-in intake.",
            "Identity and admission checks may still refuse it at delivery time.",
            "No verdict, risk_score, or prediction_id exists yet.",
        ],
        "next_action": {
            "tool": poll_tool,
            "arguments": {
                "receipt_only": True,
                "idempotency_key": idempotency_key,
            },
            "note": (
                f"Poll with {poll_tool} including the original submitted check-in "
                "fields alongside idempotency_key when polling receipt_only=True."
            ),
        },
    }
    return [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False))]


def _validate_caller_idempotency_key(arguments: Mapping[str, Any]) -> tuple[bool, str | None]:
    """Return ``(ok, caller_key_or_none)``; False when caller passed an invalid key."""
    if "idempotency_key" not in arguments or arguments["idempotency_key"] is None:
        return True, None
    key = arguments["idempotency_key"]
    if not isinstance(key, str) or not key.strip() or len(key.encode("utf-8")) > 200:
        return False, None
    return True, key


def _has_proof_for_beam(arguments: Mapping[str, Any]) -> bool:
    for field in ("client_session_id", "continuity_token"):
        val = arguments.get(field)
        if isinstance(val, str) and val.strip():
            return True
    return False


def _normalize_handoff_arguments(
    tool_name: str,
    handoff_args: dict[str, Any],
    *,
    uses_pydantic_validation: bool = True,
) -> tuple[bool, dict[str, Any]]:
    """Apply surface-matching normalization so ingress digest, BEAM delivery,
    direct fallback, and direct ``receipt_only=True`` lookup agree.

    - Surfaces dispatched through ``validate_params`` (MCP ``process_agent_update``,
      MCP ``sync_state``, and REST ``sync_state``) apply alias normalization,
      ``apply_param_aliases``, and Pydantic coercion / nested submodel defaults.
    - Direct REST ``process_agent_update`` bypasses ``validate_params`` in
      ``execute_http_tool``; validate read-only via ``ProcessAgentUpdateParams``
      without mutating caller fields or expanding nested submodel defaults.
    """
    normalized = dict(handoff_args)
    if not uses_pydantic_validation:
        try:
            from src.mcp_handlers.schemas.core import ProcessAgentUpdateParams

            ProcessAgentUpdateParams.model_validate(normalized)
        except Exception:
            return False, handoff_args
        return True, normalized

    if tool_name == "sync_state":
        try:
            from src.mcp_handlers.tool_stability import resolve_tool_alias

            _actual, alias = resolve_tool_alias(tool_name)
            if alias is not None and alias.param_normalizer is not None:
                alias.param_normalizer(normalized)
        except Exception:
            return False, handoff_args

    try:
        from src.mcp_handlers.validators import apply_param_aliases
        from src.provenance_context import recover_mangled_s22_provenance

        normalized = apply_param_aliases("process_agent_update", normalized)
        if (
            isinstance(normalized.get("recent_tool_results"), list)
            and normalized["recent_tool_results"]
            and recover_mangled_s22_provenance(copy.deepcopy(normalized))
        ):
            # Fall back to direct validate_params so mangled S22 provenance
            # recovery warnings and lifted metadata stay byte-identical.
            return False, handoff_args
    except Exception:
        return False, handoff_args

    # Validate & coerce known ProcessAgentUpdateParams fields (e.g., "0.3" -> 0.3,
    # [0, 0, 0] -> [0.0, 0.0, 0.0]) so MCP/sync_state receipt_only validation
    # matches delivery. Invalid inputs (e.g., complexity=5.0) return False ->
    # fall back to direct path so standard Pydantic validation errors fire.
    try:
        from src.mcp_handlers.schemas.core import ProcessAgentUpdateParams

        model = ProcessAgentUpdateParams.model_validate(normalized)
        dumped = model.model_dump()
        # Preserve only caller-present keys (k in normalized) while using full
        # model_dump() values so nested submodels (e.g., recent_tool_results items)
        # carry the exact defaults that validate_params inserts on receipt_only polls,
        # without injecting synthetic defaults like response_mode="auto".
        coerced = {
            k: dumped[k]
            for k in model.model_fields_set
            if k in dumped and k in normalized
        }
        # If Pydantic's lite validator promoted lite=true/"yes" into
        # response_mode="compact", preserve that coerced mode for delivery.
        if (
            "response_mode" not in normalized
            and dumped.get("response_mode") == "compact"
        ):
            coerced["response_mode"] = "compact"
        merged = dict(normalized)
        merged.update(coerced)
        normalized = merged
    except Exception:
        return False, handoff_args

    return True, normalized


async def _maybe_wrap_sync_state_reply(
    tool_name: str,
    handoff_args: dict[str, Any],
    result: Any,
    *,
    alias_response_mode: str | None = None,
) -> Any:
    """Preserve sync_state's experience envelope while keeping §7.1 timing fields."""
    if tool_name != "sync_state":
        return result
    payload_before, _kind = _extract_reply_dict(result)
    timing_fields = {
        k: payload_before[k]
        for k in ("received_at", "intake_delay_ms", "late")
        if isinstance(payload_before, dict) and k in payload_before
    }
    try:
        from src.mcp_handlers.middleware import DispatchContext
        from src.mcp_handlers.middleware.envelope_step import apply_experience_envelope
        from src.mcp_handlers.support.param_normalization import (
            ALIAS_RESPONSE_MODE_KEY,
            SYNC_STATE_ALIAS_KEY,
        )

        env_args = dict(handoff_args)
        if alias_response_mode:
            env_args.setdefault(ALIAS_RESPONSE_MODE_KEY, alias_response_mode)
            if alias_response_mode == "receipt":
                env_args.setdefault(SYNC_STATE_ALIAS_KEY, True)

        ctx = DispatchContext(original_name="sync_state")
        wrapped = await apply_experience_envelope(
            "process_agent_update", env_args, ctx, _normalize_waiter_result(result)
        )
        if timing_fields:
            env_payload, env_kind = _extract_reply_dict(wrapped)
            if isinstance(env_payload, dict):
                updated = dict(env_payload)
                updated.update(timing_fields)
                return _rewrite_reply_dict(wrapped, env_kind, updated)
        return wrapped
    except Exception:
        return result


async def maybe_handoff_checkin(
    *,
    tool_name: str,
    arguments: MutableMapping[str, Any],
    direct_execute: Callable[[], Awaitable[Any]],
    signals: Any = None,
    csid_transport_injected: bool = False,
    csid_injected_source: str | None = None,
    agent_scope: str | None = None,
    uses_pydantic_validation: bool = True,
    enforce_rate_limit: bool = False,
    submit_fn: Callable[..., tuple[int | None, dict[str, Any] | None, str | None]] = _submit_to_beam,
    environ: Mapping[str, str] | None = None,
) -> Any:
    """Pre-DB-wait check-in hand-off entrypoint for REST and MCP ingress.

    When ``UNITARES_CHECKIN_INTAKE_HANDOFF`` is not ``"1"`` (default OFF),
    immediately invokes ``direct_execute()`` with zero outbound calls.
    """
    if (
        not handoff_enabled(environ)
        or _active_delivery.get() is not None
        or _in_handoff.get()
        or not is_checkin_tool(tool_name)
    ):
        return await direct_execute()

    handoff_token = _in_handoff.set(True)
    try:
        if "kwargs" in arguments:
            # Unwrapped kwargs calls bypass hand-off normalization, EXCEPT we must
            # still prevent a wrapped check-in write from overtaking an earlier
            # pending report for the same identity (§4.4).
            try:
                from src.mcp_handlers.middleware.params_step import unwrapped_view

                unwrapped = unwrapped_view(dict(arguments))
            except Exception:
                unwrapped = dict(arguments)
            unwrapped_ro = unwrapped.get("receipt_only")
            if unwrapped_ro is None or unwrapped_ro is False:
                wrapped_resolved = await resolve_caller_without_pg(
                    unwrapped,
                    signals=signals,
                    csid_transport_injected=csid_transport_injected,
                    csid_injected_source=csid_injected_source,
                    agent_scope=agent_scope,
                )
                if wrapped_resolved is not None and _registry.has_other_pending(
                    wrapped_resolved[0]
                ):
                    return make_grant_error_reply(
                        (
                            "Check-in intake has an earlier pending report for this identity; "
                            "retry after pending check-ins settle to preserve check-in order."
                        ),
                        error_code="CHECKIN_INTAKE_BACKPRESSURE",
                        error_category="dependency_error",
                        reason="pending_queue_kwargs_bypass_blocked",
                    )
            return await direct_execute()

        receipt_only = arguments.get("receipt_only")
        if receipt_only is not None and receipt_only is not False:
            return await direct_execute()

        if not uses_pydantic_validation:
            include_assessment_result = arguments.get("include_assessment_result")
            if (
                include_assessment_result is not None
                and type(include_assessment_result) is not bool
            ):
                return await direct_execute()

        key_ok, caller_key = _validate_caller_idempotency_key(arguments)
        if not key_ok:
            return await direct_execute()

        # Fast check: BEAM bearer token must exist to submit.
        env = os.environ if environ is None else environ
        if not (env.get("LEASE_PLANE_BEARER_TOKEN") or "").strip():
            _rate_limited_warning(
                "checkin intake handoff enabled but LEASE_PLANE_BEARER_TOKEN is unset; "
                "falling back to direct execution"
            )
            return await direct_execute()

        resolved = await resolve_caller_without_pg(
            arguments,
            signals=signals,
            csid_transport_injected=csid_transport_injected,
            csid_injected_source=csid_injected_source,
            agent_scope=agent_scope,
        )
        if resolved is None:
            return await direct_execute()
        agent_uuid, proof_origin, canonical_csid = resolved

        async def _direct_or_backpressure(reason: str) -> Any:
            if _registry.has_other_pending(agent_uuid):
                return make_grant_error_reply(
                    (
                        "Check-in intake has an earlier pending report for this identity; "
                        "retry after pending check-ins settle to preserve check-in order."
                    ),
                    error_code="CHECKIN_INTAKE_BACKPRESSURE",
                    error_category="dependency_error",
                    reason=reason,
                )
            return await direct_execute()

        # If the caller supplied an explicit agent_id that differs from the
        # resolved UUID (label alias or cross-agent attempt), fall back so
        # inject_identity / handler validation enforces alias & impersonation rules
        # (unless an earlier report for this identity is already pending in BEAM).
        explicit_agent_id = arguments.get("agent_id")
        if (
            explicit_agent_id is not None
            and str(explicit_agent_id).strip()
            and str(explicit_agent_id).strip() != agent_uuid
        ):
            return await _direct_or_backpressure("pending_queue_explicit_agent_id")

        handoff_args = dict(arguments)
        # BEAM rejects any arguments containing the `receipt_only` key even when False;
        # only None or literal False reach here (True and non-bool values routed direct above).
        handoff_args.pop("receipt_only", None)
        if not _has_proof_for_beam(handoff_args):
            if canonical_csid:
                handoff_args["client_session_id"] = canonical_csid
            else:
                return await _direct_or_backpressure("pending_queue_missing_proof")

        norm_ok, handoff_args = _normalize_handoff_arguments(
            tool_name,
            handoff_args,
            uses_pydantic_validation=uses_pydantic_validation,
        )
        if not norm_ok:
            return await _direct_or_backpressure("pending_queue_normalization_fallback")

        # Compute sync_state alias default AFTER Pydantic normalization so coerced
        # `lite="false"` stays False (preserving receipt default) and coerced
        # `lite="yes"` becomes True (taking compact mode via core.py).
        raw_lite = handoff_args.get("lite")
        lite_requested = (
            raw_lite is True
            or raw_lite == 1
            or (
                isinstance(raw_lite, str)
                and raw_lite.strip().lower() in ("true", "yes", "1")
            )
        )
        alias_response_mode = (
            "receipt"
            if (
                tool_name == "sync_state"
                and not handoff_args.get("response_mode")
                and not lite_requested
            )
            else None
        )

        effective_key = caller_key or f"intake-{secrets.token_hex(16)}"
        handoff_args["idempotency_key"] = effective_key
        received_at = datetime.now(timezone.utc).isoformat()

        fallback_client_hint = None
        local_stdio = False
        try:
            from src.mcp_handlers.context import (
                get_context_client_hint,
                is_local_stdio_call,
            )

            fallback_client_hint = get_context_client_hint()
            local_stdio = bool(is_local_stdio_call())
        except Exception:
            pass
        transport_provenance = extract_transport_provenance(
            signals,
            fallback_client_hint=fallback_client_hint,
            local_stdio=local_stdio,
        )

        try:
            delivery_grant, claims = mint_delivery_grant(
                agent_uuid=agent_uuid,
                queue_key=agent_uuid,
                idempotency_key=effective_key,
                arguments=handoff_args,
                proof_origin=proof_origin,
                csid_transport_injected=csid_transport_injected,
                received_at=received_at,
                client_fingerprint=(
                    getattr(signals, "ip_ua_fingerprint", None) if signals is not None else None
                ),
                alias_response_mode=alias_response_mode,
                sync_state_alias=(tool_name == "sync_state"),
                transport_provenance=transport_provenance,
                environ=environ,
            )
        except DeliveryGrantConfigError as exc:
            _rate_limited_warning(
                "checkin intake handoff cannot mint delivery grant (%s); falling back to direct execution",
                exc,
            )
            return await _direct_or_backpressure("pending_queue_grant_config_error")
        except Exception as exc:
            logger.debug("checkin intake handoff grant mint failed (%s); using direct path", exc)
            return await _direct_or_backpressure("pending_queue_grant_mint_error")

        # Preserve MCP / dispatch_tool per-identity rate limiting before handing
        # off to BEAM (which delivers via direct REST). Released on direct
        # fallback so _run_pipeline never double-charges the same call.
        charged_rate_ts: float | None = None
        if enforce_rate_limit:
            from src.mcp_handlers.error_helpers import rate_limit_error
            from src.rate_limiter import get_rate_limiter

            rate_limiter = get_rate_limiter()
            allowed, _rl_msg = rate_limiter.check_rate_limit(agent_uuid)
            if not allowed:
                return rate_limit_error(agent_uuid, rate_limiter.get_stats(agent_uuid))
            history = rate_limiter.request_history.get(agent_uuid)
            if history:
                charged_rate_ts = history[-1]

        def _release_rate_charge() -> None:
            nonlocal charged_rate_ts
            if charged_rate_ts is None:
                return
            try:
                from src.rate_limiter import get_rate_limiter

                history = get_rate_limiter().request_history.get(agent_uuid)
                if history:
                    history.remove(charged_rate_ts)
            except ValueError:
                pass
            finally:
                charged_rate_ts = None

        content_digest = claims.content_digest
        deadline_ms = handoff_deadline_ms(environ)
        deadline_s = deadline_ms / 1000.0
        started = time.monotonic()

        waiter = _registry.register(agent_uuid, effective_key, content_digest)
        _registry.mark_pending(agent_uuid, effective_key)
        try:
            status, body, err = await asyncio.to_thread(
                submit_fn,
                queue_key=agent_uuid,
                arguments=handoff_args,
                delivery_grant=delivery_grant,
                received_at=received_at,
                environ=environ,
            )

            # Explicit content conflict MUST take precedence over any waiter state
            # so a concurrent conflicting submission never inherits another report's reply.
            if status == 409 and isinstance(body, dict) and body.get("error") == "key_conflict":
                _registry.clear_pending(agent_uuid, effective_key)
                _registry.unregister(agent_uuid, effective_key, content_digest, waiter)
                return make_grant_error_reply(
                    "This idempotency key is already bound to different submitted check-in content.",
                    error_code="CHECKPOINT_KEY_CONFLICT",
                    error_category="validation_error",
                    reason="checkpoint_key_conflict",
                )

            # If BEAM already delivered this exact content back while submit was returning
            # (even if the submit response read timed out), return the completed result directly!
            if waiter.done() and not waiter.cancelled():
                return await _maybe_wrap_sync_state_reply(
                    tool_name,
                    handoff_args,
                    waiter.result(),
                    alias_response_mode=alias_response_mode,
                )

            # Require BEAM's durable 202 sync ack BEFORE returning any pending receipt.
            if (
                status != 202
                or not isinstance(body, dict)
                or body.get("stored") is not True
                or not isinstance(body.get("intake_id"), str)
                or not body["intake_id"]
            ):
                _registry.unregister(agent_uuid, effective_key, content_digest, waiter)
                beam_error = body.get("error") if isinstance(body, dict) else None
                has_other_pending = _registry.has_other_pending(
                    agent_uuid, exclude_key=effective_key
                )

                # §4.4 FIFO ordering invariant: only fail open to direct execution
                # when we have affirmative evidence that no earlier report for this
                # identity remains queued in BEAM:
                # 1. BEAM intake is explicitly disabled (HTTP 404). NOTE: HTTP 503
                #    `intake_not_running` happens during startup/journal restarts
                #    while durable items may still exist on disk, so it stays
                #    backpressured (never cleared or bypassed).
                # 2. BEAM explicitly proved queue_has_pending == False on
                #    intake_draining / intake_full / intake_fenced / 413 too_large.
                # 3. BEAM TCP port refuses connection (fail-open availability when
                #    BEAM is down; Exit Check 6 requires draining before orderly stop)
                #    or returned 202 stored=False AND this process has no earlier
                #    pending item for this identity.
                # 4. Permanent HTTP 422 schema rejection returns a non-retryable
                #    validation error rather than retryable backpressure.
                intake_off = status == 404
                beam_proved_empty = (
                    isinstance(body, dict)
                    and body.get("queue_has_pending") is False
                    and (
                        (
                            status == 503
                            and beam_error in ("intake_draining", "intake_full", "intake_fenced")
                        )
                        or status == 413
                    )
                )
                conn_refused = err is not None and "ConnectionRefused" in err
                explicit_not_stored = (
                    status == 202
                    and isinstance(body, dict)
                    and body.get("stored") is False
                )

                if intake_off:
                    _registry.clear_agent_pending(agent_uuid)
                    _release_rate_charge()
                    _rate_limited_warning(
                        "checkin intake is disabled (HTTP 404); falling back to direct execution",
                    )
                    return await direct_execute()

                if status == 422:
                    _registry.clear_pending(agent_uuid, effective_key)
                    detail = (
                        body.get("detail")
                        if isinstance(body, dict) and isinstance(body.get("detail"), str)
                        else "invalid check-in intake arguments"
                    )
                    return make_grant_error_reply(
                        f"Check-in arguments rejected by intake validation ({detail})",
                        error_code="INVALID_PARAM",
                        error_category="validation_error",
                        reason="intake_schema_invalid",
                    )

                if beam_proved_empty or ((conn_refused or explicit_not_stored) and not has_other_pending):
                    _registry.clear_pending(agent_uuid, effective_key)
                    _release_rate_charge()
                    if err is not None:
                        _rate_limited_warning(
                            "checkin intake submit failed (%s); falling back to direct execution",
                            err,
                        )
                    else:
                        _rate_limited_warning(
                            "checkin intake submit refused (HTTP %s, %s); falling back to direct execution",
                            status,
                            beam_error or "not_stored",
                        )
                    return await direct_execute()

                # Do NOT bypass directly to PG; preserve §4.4 per-identity FIFO order.
                # Keep effective_key marked pending only if the failure was ambiguous
                # (BEAM may have persisted it); clear if BEAM definitely refused it.
                definite_refusal = (
                    beam_error in ("intake_draining", "intake_full", "intake_fenced", "intake_not_running")
                    or explicit_not_stored
                    or conn_refused
                    or (status is not None and 400 <= status < 500)
                )
                if definite_refusal:
                    _registry.clear_pending(agent_uuid, effective_key)
                reason_code = (
                    str(beam_error)
                    if isinstance(beam_error, str) and beam_error
                    else ("intake_transport_error" if err is not None else f"intake_http_{status}")
                )
                _rate_limited_warning(
                    "checkin intake backpressured/ambiguous (%s); refusing out-of-order direct bypass",
                    reason_code,
                )
                return make_grant_error_reply(
                    (
                        "Check-in intake cannot guarantee an empty queue for this identity "
                        "after a backpressured or ambiguous submit; retry after pending "
                        "check-ins settle to preserve check-in order."
                    ),
                    error_code="CHECKIN_INTAKE_BACKPRESSURE",
                    error_category="dependency_error",
                    reason=reason_code,
                )

            # A resubmitted parked item is queued for fresh delivery; invalidate any
            # cached refusal from the prior parked attempt and wait for the new outcome.
            if body.get("resubmitted") is True:
                _registry.invalidate_early_result(agent_uuid, effective_key, content_digest)
            elif body.get("duplicate") is True:
                # Duplicate key already settled (or just completed in Python before BEAM's
                # Journal.settle finished): return immediately without waiting 5 s.
                recent = _registry.get_recent_result(agent_uuid, effective_key, content_digest)
                if recent is not None:
                    _registry.clear_pending(agent_uuid, effective_key)
                    _registry.unregister(agent_uuid, effective_key, content_digest, waiter)
                    return await _maybe_wrap_sync_state_reply(
                        tool_name,
                        handoff_args,
                        recent,
                        alias_response_mode=alias_response_mode,
                    )
                if body.get("already_settled") is True:
                    _registry.clear_pending(agent_uuid, effective_key)
                    _registry.unregister(agent_uuid, effective_key, content_digest, waiter)
                    _release_rate_charge()
                    arguments["idempotency_key"] = effective_key
                    return await direct_execute()

            intake_id = body["intake_id"]
            receipt_received_at = (
                body["received_at"]
                if isinstance(body.get("received_at"), str) and body["received_at"]
                else received_at
            )

            if waiter.done() and not waiter.cancelled():
                return await _maybe_wrap_sync_state_reply(
                    tool_name,
                    handoff_args,
                    waiter.result(),
                    alias_response_mode=alias_response_mode,
                )

            remaining = max(0.0, deadline_s - (time.monotonic() - started))
            try:
                completed = await asyncio.wait_for(asyncio.shield(waiter), timeout=remaining)
                return await _maybe_wrap_sync_state_reply(
                    tool_name,
                    handoff_args,
                    completed,
                    alias_response_mode=alias_response_mode,
                )
            except asyncio.TimeoutError:
                if waiter.done() and not waiter.cancelled():
                    return await _maybe_wrap_sync_state_reply(
                        tool_name,
                        handoff_args,
                        waiter.result(),
                        alias_response_mode=alias_response_mode,
                    )
                return build_accepted_pending_receipt(
                    intake_id=intake_id,
                    idempotency_key=effective_key,
                    received_at=receipt_received_at,
                    deadline_ms=deadline_ms,
                    tool_name=tool_name,
                )
        finally:
            _registry.unregister(agent_uuid, effective_key, content_digest, waiter)
    finally:
        _in_handoff.reset(handoff_token)
