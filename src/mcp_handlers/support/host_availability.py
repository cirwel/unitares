"""Observed provider availability for subscription-CLI hosts and the HF router.

``host_adapter_available`` sees only the local side: flag, CLI, bearer. A
provider account at its usage limit, or logged out, still has a working CLI,
so every call to it fails the same way until the limit resets. Outages rotate
between providers (Claude one week, Codex the next), so a manual switch that
someone must remember to flip back is the wrong tool.

This module learns availability from failures the adapter already sees:

* ``classify`` reads a failed call's provider error and says whether it is a
  quota/rate limit or an auth failure, and when the provider says to retry.
  An error it does not recognise is NOT classified, so a wording change can
  only cost a wasted attempt, never take a working host out of rotation.
* ``record_unavailable`` starts a cooldown: until the provider's own reset
  time when it states one (Codex: "try again at Sep 29th, 2026 9:10 PM"),
  otherwise an exponential backoff. Both are capped, so a limit lifted early
  (credits bought, a login fixed) is noticed within hours.
* ``cooldown`` is what availability probing consults; ``clear`` runs on the
  next success.

Reads stay in process: ``host_adapter_available`` is sync and on the hot
path, so ``cooldown`` never touches the database. Each cooldown is also
written through to PostgreSQL (``core.provider_cooldowns``, with ``expires_at``
= end of the window) by the ``*_async`` variants the async call sites use, and
``load_from_store`` (with ``load_from_redis`` kept as a compatibility alias)
refills the cache at startup, so a gov restart no longer forgets that a
provider is at its limit and spends a failed call finding out again.
PostgreSQL persistence uses bounded failure isolation: every async PostgreSQL
operation (including pool bootstrap) is bounded by ``DB_TIMEOUT_S`` (2.0s),
and a down or slow database falls back to in-process behaviour rather than
raising an exception. Nothing polls a provider.

The HTTP HF router uses the same cooldown store after observed 401/402/429
responses. A token alone does not prove an account has usable credits.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
import threading
import time
import weakref
from datetime import datetime, timedelta
from typing import Any, Optional

logger = logging.getLogger(__name__)

#: Backoff when the provider states no reset time: 30 min, doubling, capped.
BACKOFF_BASE_S = 30 * 60
BACKOFF_CAP_S = 6 * 3600
#: A stated reset time is honoured, but never beyond this: re-probing once
#: costs one failed call, while trusting a far date can hide a fixed account.
STATED_RESET_CAP_S = 12 * 3600

_QUOTA_MARKERS = (
    "usage limit", "weekly limit", "rate limit", "rate_limit", "ratelimit",
    "quota", "resource_exhausted", "resource exhausted", "too many requests",
    "credit balance is too low", "purchase more credits", "limit reached",
)
_AUTH_MARKERS = (
    "not logged in", "not signed in", "please run /login", "please sign in",
    "you are not logged into", "authentication failed", "authentication required",
    "unauthorized", "invalid api key", "account has been suspended", "account suspended",
)

_MONTHS = "jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec"
# Codex: "try again at Sep 29th, 2026 9:10 PM"
_CODEX_RESET = re.compile(
    rf"try again at\s+(?P<mon>{_MONTHS})[a-z]*\.?\s+(?P<day>\d{{1,2}})(?:st|nd|rd|th)?,?"
    r"\s+(?P<year>\d{4})\s+(?P<hour>\d{1,2}):(?P<minute>\d{2})\s*(?P<ampm>am|pm)",
    re.IGNORECASE,
)
# Claude CLI: "... usage limit reached|1790000000" (epoch seconds)
_EPOCH_RESET = re.compile(r"limit reached\|(?P<epoch>\d{9,11})\b", re.IGNORECASE)
# Claude CLI: "... resets 3pm" / "resets 3:30am"
_CLOCK_RESET = re.compile(
    r"resets?\s+(?:at\s+)?(?P<hour>\d{1,2})(?::(?P<minute>\d{2}))?\s*(?P<ampm>am|pm)\b",
    re.IGNORECASE,
)

#: Legacy Redis key prefix (kept for backwards-compatible startup fallback in
#: ``load_from_redis``).
REDIS_KEY_PREFIX = "unitares:host_cooldown:"
#: Bound on every legacy Redis await.
REDIS_TIMEOUT_S = 1.0
#: Acquisition and statement timeout for PostgreSQL cooldown persistence.
DB_TIMEOUT_S = 2.0

_lock = threading.Lock()
# host_id -> {"reason", "retry_after" (epoch s), "retry_after_source",
#             "failures", "detail", "recorded_at" (epoch s)}
_state: dict[str, dict[str, Any]] = {}
# Monotonic per-host mutation counter bumped on every local record/clear AND
# again before releasing _write_lock after the store write/delete commits, so
# an in-flight startup load_from_store() cannot resurrect a cooldown even if it
# starts mid-delete and reads the row before DELETE commits.
_host_generation: dict[str, int] = {}
# Monotonic per-host failure epoch bumped when record_unavailable() or
# record_unavailable_async() begins (before acquiring _write_lock), so
# single-flight clear coalescers never join a clear started before a queued
# failure.
_record_seq: dict[str, int] = {}


def record_epoch(host_id: str) -> int:
    """Return the monotonic failure-observation epoch for ``host_id``."""
    with _lock:
        return _record_seq.get(host_id, 0)


def _stated_reset(text: str, now: float) -> Optional[float]:
    """The provider's own retry time, as epoch seconds, if the text states one."""
    m = _CODEX_RESET.search(text)
    if m:
        try:
            stamp = datetime.strptime(
                f"{m['mon'][:3].title()} {int(m['day'])} {m['year']} "
                f"{int(m['hour'])}:{m['minute']} {m['ampm'].upper()}",
                "%b %d %Y %I:%M %p",
            )
            return stamp.timestamp()  # the CLI reports the machine's local time
        except ValueError:
            return None
    m = _EPOCH_RESET.search(text)
    if m:
        return float(m["epoch"])
    m = _CLOCK_RESET.search(text)
    if m:
        hour = int(m["hour"]) % 12 + (12 if m["ampm"].lower() == "pm" else 0)
        base = datetime.fromtimestamp(now)
        stamp = base.replace(hour=hour, minute=int(m["minute"] or 0), second=0, microsecond=0)
        if stamp.timestamp() <= now:
            stamp += timedelta(days=1)
        return stamp.timestamp()
    return None


def classify(text: str, *, now: Optional[float] = None) -> Optional[dict[str, Any]]:
    """{"reason": "quota"|"auth", "stated_reset": epoch|None}, or None.

    None means "not recognisably a provider-availability failure": the caller
    must treat it as an ordinary failure and take no host out of rotation.
    """
    if not text:
        return None
    low = text.lower()
    if any(marker in low for marker in _QUOTA_MARKERS):
        reason = "quota"
    elif any(marker in low for marker in _AUTH_MARKERS):
        reason = "auth"
    else:
        return None
    now = time.time() if now is None else now
    return {"reason": reason, "stated_reset": _stated_reset(text, now)}


def record_unavailable(
    host_id: str, classified: dict[str, Any], *, detail: str = "",
    now: Optional[float] = None, _bump_epoch: bool = True,
) -> dict[str, Any]:
    """Start or extend a cooldown for ``host_id``; returns the public view."""
    now = time.time() if now is None else now
    with _lock:
        previous = _state.get(host_id, {})
        # One backoff step per cooldown window: calls that were already in
        # flight when the outage began fail too, and must not each double it.
        still_cooling = previous.get("retry_after", 0) > now
        failures = previous.get("failures", 0) + (0 if still_cooling else 1)
        failures = max(failures, 1)
        stated = classified.get("stated_reset")
        if isinstance(stated, (int, float)) and stated > now:
            retry_after = min(stated, now + STATED_RESET_CAP_S)
            source = "provider"
        else:
            retry_after = now + min(BACKOFF_CAP_S, BACKOFF_BASE_S * 2 ** (failures - 1))
            source = "backoff"
        # Inside a running window a guess changes nothing: it must neither
        # shorten the cooldown nor overwrite a reset the provider stated. Only
        # the provider's own statement moves it (it knows; we back off blind),
        # so a stated reset is taken even when it is earlier. A kept window
        # keeps its reason and detail too: "cooling after an auth failure
        # until the quota resets" would name the wrong cause.
        reason, detail, recorded_at = classified.get("reason"), detail[:200], now
        # Of two stated resets the later statement wins, by when each failure
        # was seen, not when it got here: a call that saw its failure first
        # can arrive second (its Redis read is awaited), and must not
        # overwrite the newer statement. ``_adopt`` applies the same rule.
        stale_statement = (
            still_cooling and source == "provider"
            and previous.get("retry_after_source") == "provider"
            and now < previous.get("recorded_at", 0.0)
        )
        if (still_cooling and source == "backoff") or stale_statement:
            retry_after, source = previous["retry_after"], previous["retry_after_source"]
            reason, detail = previous["reason"], previous["detail"]
            recorded_at = previous.get("recorded_at", now)
        _state[host_id] = {
            "reason": reason,
            "retry_after": retry_after,
            "retry_after_source": source,
            "failures": failures,
            "detail": detail,
            "recorded_at": recorded_at,
        }
        _host_generation[host_id] = _host_generation.get(host_id, 0) + 1
        if _bump_epoch:
            _record_seq[host_id] = _record_seq.get(host_id, 0) + 1
        return _public(host_id, _state[host_id])


def cooldown(host_id: str, *, now: Optional[float] = None) -> Optional[dict[str, Any]]:
    """The active cooldown for ``host_id``, or None once it has lapsed.

    A lapsed cooldown keeps its failure count, so a host that fails again
    right after re-probing backs off longer; ``clear`` resets it."""
    now = time.time() if now is None else now
    with _lock:
        entry = _state.get(host_id)
        if not entry or entry["retry_after"] <= now:
            return None
        return _public(host_id, entry)


def clear(host_id: str) -> None:
    with _lock:
        _state.pop(host_id, None)
        _host_generation[host_id] = _host_generation.get(host_id, 0) + 1


# --- Durable PostgreSQL store (primary) & legacy Redis fallback -----------


def _get_db() -> Any:
    """The shared PostgreSQL backend, or None. Tests replace this seam."""
    from src.db import get_db

    return get_db()


async def _get_redis() -> Any:
    """The shared Redis client, or None. Kept for legacy ``load_from_redis``."""
    from src.cache.redis_client import get_redis

    return await get_redis()


def _redis_configured() -> bool:
    """Whether Redis is meant to be in use (``REDIS_ENABLED`` not off)."""
    try:
        from src.cache.redis_client import is_redis_enabled

        return is_redis_enabled()
    except Exception:
        return False


#: Sentinel returned by ``_bounded_pg`` / ``_bounded`` on timeout or error
#: (distinguished from ``None`` so callers can tell a failed query apart from
#: an absent/empty result).
_FAILED = object()


async def _bounded_pg(op, what: str) -> Any:
    """Acquire a PostgreSQL connection and run ``op(conn)`` within ``DB_TIMEOUT_S``.

    Returns ``None`` when no DB backend is configured, ``_FAILED`` on timeout
    or error; never raises. Passes ``timeout=DB_TIMEOUT_S`` to ``acquire()``
    and statements for clean asyncpg cancellation AND wraps the full coroutine
    (including pool initialization in ``_ensure_pool()``) in
    ``asyncio.wait_for(..., timeout=DB_TIMEOUT_S)`` so pool bootstrap cannot
    exceed the caller latency budget.
    """
    async def _run() -> Any:
        db = _get_db()
        if db is None:
            return None
        async with db.acquire(timeout=DB_TIMEOUT_S) as conn:
            return await op(conn)

    try:
        return await asyncio.wait_for(_run(), timeout=DB_TIMEOUT_S)
    except (TimeoutError, asyncio.TimeoutError):
        logger.warning(
            "[HOST_COOLDOWN] Postgres %s timed out after %ss; in-process only",
            what, DB_TIMEOUT_S,
        )
    except ConnectionError as exc:
        msg = str(exc).lower()
        if "timeout" in msg or "exhausted" in msg:
            logger.warning(
                "[HOST_COOLDOWN] Postgres %s timed out/exhausted: %s; in-process only",
                what, exc,
            )
        else:
            logger.debug("[HOST_COOLDOWN] Postgres %s failed: %s", what, exc)
    except Exception as exc:  # fail soft: the in-process state is authoritative here
        logger.debug("[HOST_COOLDOWN] Postgres %s failed: %s", what, exc)
    return _FAILED


async def _bounded(op, what: str) -> Any:
    """Run ``op(redis)`` under REDIS_TIMEOUT_S. None when Redis is not
    configured or reachable, ``_FAILED`` on a timeout or error; never raises."""

    async def _run() -> Any:
        redis = await _get_redis()
        if redis is None:
            return None
        return await op(redis)

    try:
        return await asyncio.wait_for(_run(), timeout=REDIS_TIMEOUT_S)
    except asyncio.TimeoutError:
        logger.warning("[HOST_COOLDOWN] Redis %s timed out after %ss; in-process only",
                       what, REDIS_TIMEOUT_S)
    except Exception as exc:  # fail soft: the in-process state is authoritative here
        logger.debug("[HOST_COOLDOWN] Redis %s failed: %s", what, exc)
    return _FAILED


def _decode(raw: Any) -> Optional[dict[str, Any]]:
    """A stored JSON entry (legacy Redis), or None when missing/malformed."""
    if raw is None:
        return None
    try:
        entry = json.loads(raw.decode() if isinstance(raw, (bytes, bytearray)) else raw)
        entry["retry_after"] = float(entry["retry_after"])
        entry["recorded_at"] = float(entry.get("recorded_at") or 0.0)
        entry["failures"] = max(int(entry.get("failures") or 1), 1)
        if entry.get("retry_after_source") not in ("provider", "backoff"):
            return None
        entry["reason"] = entry.get("reason")
        entry["detail"] = str(entry.get("detail") or "")[:200]
        return entry
    except (TypeError, ValueError, KeyError, AttributeError):
        return None


def _decode_row(row: Any) -> Optional[dict[str, Any]]:
    """Decode a ``core.provider_cooldowns`` row into the internal dict shape."""
    if row is None:
        return None
    try:
        source = row["retry_after_source"]
        if source not in ("provider", "backoff"):
            return None
        return {
            "reason": row["reason"],
            "retry_after": float(row["retry_after"]),
            "retry_after_source": source,
            "failures": max(int(row["failures"] or 1), 1),
            "detail": str(row["detail"] or "")[:200],
            "recorded_at": float(row["recorded_at"] or 0.0),
        }
    except (TypeError, ValueError, KeyError, AttributeError):
        return None


def _adopt(
    host_id: str,
    incoming: Optional[dict[str, Any]],
    now: float,
    *,
    expected_generation: Optional[int] = None,
) -> bool:
    """Merge a stored entry into the cache under the window rules.

    The same rules ``record_unavailable`` applies: a guess never shortens or
    overrides a live window, a provider-stated reset beats a guess, and of
    two stated resets the later statement wins. The 12h cap holds even for a
    copy this process did not write. When ``expected_generation`` is given,
    skips adoption if the host was locally mutated since the read began.
    Returns whether the cache changed."""
    if incoming is None or incoming["retry_after"] <= now:
        return False
    incoming = {**incoming, "retry_after": min(incoming["retry_after"], now + STATED_RESET_CAP_S)}
    with _lock:
        if (
            expected_generation is not None
            and _host_generation.get(host_id, 0) != expected_generation
        ):
            return False
        current = _state.get(host_id)
        if current is not None and current["retry_after"] > now:
            cur_src, inc_src = current["retry_after_source"], incoming["retry_after_source"]
            if cur_src == "provider" and inc_src == "backoff":
                take = False
            elif cur_src == "backoff" and inc_src == "provider":
                take = True
            elif cur_src == "provider":
                take = incoming["recorded_at"] > current.get("recorded_at", 0.0)
            else:
                take = incoming["retry_after"] > current["retry_after"]
            if not take:
                if incoming["failures"] > current["failures"]:
                    current["failures"] = incoming["failures"]
                    return True
                return False
            incoming["failures"] = max(incoming["failures"], current["failures"])
        elif current is not None:  # lapsed: keep the longer failure history
            incoming["failures"] = max(incoming["failures"], current["failures"])
        _state[host_id] = incoming
        return True


async def _pull_pg(host_id: str, now: float) -> None:
    """Pull a single host's cooldown from ``core.provider_cooldowns``."""
    async def _query(conn: Any) -> Any:
        return await conn.fetchrow(
            "SELECT host_id, reason, retry_after, retry_after_source, "
            "failures, detail, recorded_at "
            "FROM core.provider_cooldowns "
            "WHERE host_id = $1 AND expires_at > now()",
            host_id,
            timeout=DB_TIMEOUT_S,
        )

    row = await _bounded_pg(_query, f"read {host_id}")
    if row is not _FAILED and row is not None:
        _adopt(host_id, _decode_row(row), now)


# Per event loop, per host: one async write sequence at a time. Overlapping
# calls for one host (a success and a limit failure in flight together) would
# otherwise race their UPSERT and DELETE over the network, and completion
# order, not observation order, would decide what a restart reloads.
_write_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[str, asyncio.Lock]]" = (
    weakref.WeakKeyDictionary()
)


# Hosts whose recovery delete was skipped and already logged; cleared once a
# delete for the host lands, so one DB outage logs once per host.
_stale_copy_warned: set[str] = set()


def _write_lock(host_id: str) -> asyncio.Lock:
    per_loop = _write_locks.setdefault(asyncio.get_running_loop(), {})
    return per_loop.setdefault(host_id, asyncio.Lock())


async def _sync_pg(host_id: str, now: float) -> Any:
    """Make ``core.provider_cooldowns`` match the cache's view of ``host_id``:
    UPSERT while a window is live, DELETE otherwise. Called under the host's
    write lock, so the last sequence to run writes the final state."""
    with _lock:
        entry = dict(_state.get(host_id) or {})
    ttl = math.ceil(entry.get("retry_after", 0) - now)
    if ttl <= 0:
        async def _delete(conn: Any) -> Any:
            return await conn.execute(
                "DELETE FROM core.provider_cooldowns WHERE host_id = $1",
                host_id,
                timeout=DB_TIMEOUT_S,
            )

        return await _bounded_pg(_delete, f"delete {host_id}")

    async def _upsert(conn: Any) -> Any:
        return await conn.execute(
            "INSERT INTO core.provider_cooldowns "
            "(host_id, reason, retry_after, retry_after_source, failures, "
            "detail, recorded_at, expires_at, updated_at) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, "
            "now() + ($8 * INTERVAL '1 second'), now()) "
            "ON CONFLICT (host_id) DO UPDATE SET "
            "reason = EXCLUDED.reason, "
            "retry_after = EXCLUDED.retry_after, "
            "retry_after_source = EXCLUDED.retry_after_source, "
            "failures = CASE "
            "    WHEN core.provider_cooldowns.expires_at <= now() THEN EXCLUDED.failures "
            "    ELSE GREATEST(core.provider_cooldowns.failures, EXCLUDED.failures) "
            "END, "
            "detail = EXCLUDED.detail, "
            "recorded_at = EXCLUDED.recorded_at, "
            "expires_at = EXCLUDED.expires_at, "
            "updated_at = now() "
            "WHERE core.provider_cooldowns.expires_at <= now() "
            "OR (EXCLUDED.retry_after_source = 'provider' AND core.provider_cooldowns.retry_after_source = 'backoff') "
            "OR ("
            "    EXCLUDED.retry_after_source = core.provider_cooldowns.retry_after_source "
            "    AND ("
            "        (EXCLUDED.retry_after_source = 'provider' AND EXCLUDED.recorded_at >= core.provider_cooldowns.recorded_at) "
            "        OR (EXCLUDED.retry_after_source = 'backoff' AND EXCLUDED.retry_after >= core.provider_cooldowns.retry_after)"
            "    )"
            ")",
            host_id,
            entry.get("reason"),
            float(entry["retry_after"]),
            entry["retry_after_source"],
            int(entry.get("failures", 1)),
            str(entry.get("detail") or "")[:200],
            float(entry.get("recorded_at", 0.0)),
            int(ttl),
            timeout=DB_TIMEOUT_S,
        )

    return await _bounded_pg(_upsert, f"write {host_id}")


async def record_unavailable_async(
    host_id: str, classified: dict[str, Any], *, detail: str = "",
    now: Optional[float] = None,
) -> dict[str, Any]:
    """``record_unavailable`` with PostgreSQL persistence: sync the cache from
    ``core.provider_cooldowns`` first (another process or a previous run may
    hold a live window), apply the window rules, then write the result through."""
    now = time.time() if now is None else now
    with _lock:
        _record_seq[host_id] = _record_seq.get(host_id, 0) + 1
    async with _write_lock(host_id):
        try:
            await _pull_pg(host_id, now)
            view = record_unavailable(
                host_id, classified, detail=detail, now=now, _bump_epoch=False,
            )
            await _sync_pg(host_id, now)
        finally:
            with _lock:
                _host_generation[host_id] = _host_generation.get(host_id, 0) + 1
    return view


async def clear_async(
    host_id: str,
    *,
    expected_epoch: Optional[int] = None,
) -> None:
    """``clear`` with the PostgreSQL row (and any legacy Redis key when Redis
    is enabled) removed too, so a restart after a recovered provider does not
    bring back its old window.

    When ``expected_epoch`` is supplied, the clear is skipped if a newer
    failure has already bumped ``record_epoch(host_id)`` before this task
    acquired the per-host write lock, preventing a delayed clear from erasing
    a later failure's cooldown.

    When Redis is enabled, the PostgreSQL and legacy Redis deletes execute
    concurrently so the store-delete phase (once the per-host write lock is
    acquired) is bounded by ``max(DB_TIMEOUT_S, REDIS_TIMEOUT_S)``. If either
    store delete fails, the stored copy outlives the recovery: a restart before
    it expires reloads the window, and the host is refused until it lapses (at
    most the 12h cap; consult fails over meanwhile). That is logged once per
    host until both deletes land."""
    redis_configured = _redis_configured()
    redis_result: Any = None
    async with _write_lock(host_id):
        if expected_epoch is not None and record_epoch(host_id) != expected_epoch:
            return
        try:
            clear(host_id)
            now = time.time()
            if redis_configured:
                key = REDIS_KEY_PREFIX + host_id
                result, redis_result = await asyncio.gather(
                    _sync_pg(host_id, now),
                    _bounded(lambda r: r.delete(key), f"legacy delete {host_id}"),
                )
            else:
                result = await _sync_pg(host_id, now)
        finally:
            with _lock:
                _host_generation[host_id] = _host_generation.get(host_id, 0) + 1
    pg_skipped = result is _FAILED or result is None
    redis_skipped = redis_configured and (redis_result is _FAILED or redis_result is None)
    skipped = pg_skipped or redis_skipped
    if not skipped:
        _stale_copy_warned.discard(host_id)
    elif host_id not in _stale_copy_warned:
        _stale_copy_warned.add(host_id)
        stores = []
        if pg_skipped:
            stores.append("core.provider_cooldowns")
        if redis_skipped:
            stores.append(f"legacy Redis ({REDIS_KEY_PREFIX}{host_id})")
        logger.warning(
            "[HOST_COOLDOWN] %s recovered but its stored cooldown in %s "
            "was not deleted; a restart before it expires reloads the old window",
            host_id,
            " and ".join(stores),
        )


async def load_from_store(*, now: Optional[float] = None) -> int:
    """Refill the cache from PostgreSQL ``core.provider_cooldowns`` at startup;
    returns how many live cooldowns were adopted. When Redis is enabled
    (``_redis_configured()`` is True), also scans legacy
    ``unitares:host_cooldown:*`` keys as a one-way rollout fallback. When Redis
    is disabled, makes zero Redis calls. DB/Redis unavailable means 0 and
    in-process behaviour."""
    now = time.time() if now is None else now
    with _lock:
        snapshot_gen = dict(_host_generation)

    async def _read_all(conn: Any) -> list[Any]:
        return await conn.fetch(
            "SELECT host_id, reason, retry_after, retry_after_source, "
            "failures, detail, recorded_at "
            "FROM core.provider_cooldowns "
            "WHERE expires_at > now()",
            timeout=DB_TIMEOUT_S,
        )

    rows = await _bounded_pg(_read_all, "startup load")
    if rows is _FAILED or not rows:
        rows = []
    adopted = 0
    for row in rows:
        try:
            host_id = str(row["host_id"])
        except (KeyError, TypeError):
            continue
        decoded = _decode_row(row)
        async with _write_lock(host_id):
            if _adopt(
                host_id,
                decoded,
                now,
                expected_generation=snapshot_gen.get(host_id, 0),
            ):
                adopted += 1
    if adopted:
        logger.info("[HOST_COOLDOWN] Restored %d provider cooldown(s) from PostgreSQL", adopted)

    if not _redis_configured():
        return adopted

    async def _read_all_redis(redis: Any) -> list[tuple[str, Any]]:
        keys = [key async for key in redis.scan_iter(match=REDIS_KEY_PREFIX + "*")]
        if not keys:
            return []
        return list(zip(keys, await redis.mget(keys)))

    redis_rows = await _bounded(_read_all_redis, "legacy startup load")
    if redis_rows is _FAILED or not redis_rows:
        return adopted
    redis_adopted = 0
    for key, raw in redis_rows:
        key_str = key.decode() if isinstance(key, (bytes, bytearray)) else str(key)
        host_id = key_str[len(REDIS_KEY_PREFIX):]
        decoded = _decode(raw)
        async with _write_lock(host_id):
            if _adopt(
                host_id,
                decoded,
                now,
                expected_generation=snapshot_gen.get(host_id, 0),
            ):
                redis_adopted += 1
    if redis_adopted:
        logger.info("[HOST_COOLDOWN] Restored %d legacy provider cooldown(s) from Redis", redis_adopted)
    return adopted + redis_adopted


async def load_from_redis(*, now: Optional[float] = None) -> int:
    """Compatibility alias for ``load_from_store()``."""
    return await load_from_store(now=now)


def _public(host_id: str, entry: dict[str, Any]) -> dict[str, Any]:
    return {
        "host_id": host_id,
        "reason": entry["reason"],
        "retry_after": datetime.fromtimestamp(entry["retry_after"]).astimezone().isoformat(
            timespec="seconds"),
        "retry_after_source": entry["retry_after_source"],
        "consecutive_failures": entry["failures"],
        "detail": entry["detail"],
    }


def _reset_for_tests() -> None:
    with _lock:
        _state.clear()
        _host_generation.clear()
        _record_seq.clear()
    _write_locks.clear()
    _stale_copy_warned.clear()
