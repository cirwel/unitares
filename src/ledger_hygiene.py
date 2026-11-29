"""Privacy-safe audit-plane telemetry for check-in ledger hygiene.

Surfaces discrete counts from PR #3420's admission-bound rejections and report
excerpt redactions into `audit.events` without persisting raw payloads, lengths,
offsets, caller-supplied extra key names, `client_session_id` bearer strings, or
unverified `agent_id` claims.

Observational only: never feeds EISV, risk, coherence, or policy enforcement.
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
from datetime import datetime, timezone
import time
from typing import Any, Mapping, Optional
import uuid

from src.db.base import AuditEvent
from src.logging_utils import get_logger
from src.report_excerpt import REDACTION_CATEGORIES

logger = get_logger(__name__)

LEDGER_HYGIENE_SCHEMA = "ledger_hygiene.v1"
EXCERPT_REDACTED_EVENT = "ledger_hygiene.excerpt_redacted"
BOUND_REJECTED_EVENT = "ledger_hygiene.bound_rejected"
UNAUTHENTICATED_AGENT_ID = "unauthenticated"

BOUND_REASON_CODES = frozenset({
    "nul_byte",
    "surrogate",
    "text_max_bytes",
    "list_max_items",
    "non_finite_float",
    "int_max_bits",
    "unsupported_type",
    "invalid_container",
    "max_depth",
    "max_keys",
    "max_nodes",
    "key_max_chars",
    "max_bytes",
    "extra_max_keys",
    "other_bounds",
})

_ALLOWED_EPISTEMIC_CLASSES = frozenset({
    "agent_report",
    "substrate_observation",
    "substrate_interpretation",
    "prediction",
    "synthetic",
})

_THROTTLE_MAX_KEYS = 256
_THROTTLE_WINDOW_SECONDS = 60.0
_THROTTLE_BURST_LIMIT = 10
_THROTTLE_MAX_FLUSHES = 8
_MAX_RECORDED_FIELDS = 8


@dataclass
class ThrottleFlushRecord:
    """Deferred suppression count emitted with `resolution_source='throttle_flush'`."""

    agent_id: str
    tool_name: str
    identity_state: str
    suppressed_since_last: int
    suppressed_last_at: str


@dataclass
class _ThrottleBucket:
    window_started_at: float
    emitted_in_window: int
    identity_state: str
    suppressed_since_last: int = 0
    last_suppressed_mono: float = 0.0
    suppressed_last_at: Optional[str] = None


class BoundRejectionThrottle:
    """Bounded LRU token-bucket throttle for admission-bound rejection audit events.

    Keys are `(verified_agent_id_or_unauthenticated, canonical_tool_name)`.
    Recent suppressions within one window attach inline to the next admitted row;
    stale suppressions (`>= window_seconds` old), closed windows on quiet keys,
    and LRU-evicted buckets emit `resolution_source='throttle_flush'` rows with
    `suppressed_last_at` so `AUDIT_VOLUME_SUMMARY_SQL` places burst weight at the
    actual instant of suppression rather than hours later.
    """

    def __init__(
        self,
        *,
        max_keys: int = _THROTTLE_MAX_KEYS,
        window_seconds: float = _THROTTLE_WINDOW_SECONDS,
        burst_limit: int = _THROTTLE_BURST_LIMIT,
        max_flushes: int = _THROTTLE_MAX_FLUSHES,
    ) -> None:
        self._max_keys = max(1, int(max_keys))
        self._window_seconds = max(0.1, float(window_seconds))
        self._burst_limit = max(1, int(burst_limit))
        self._max_flushes = max(1, int(max_flushes))
        self._buckets: OrderedDict[tuple[str, str], _ThrottleBucket] = OrderedDict()

    def clear(self) -> None:
        self._buckets.clear()

    def admit(
        self,
        key: tuple[str, str],
        *,
        identity_state: str = "unresolved",
        now_mono: Optional[float] = None,
        now_iso: Optional[str] = None,
    ) -> Optional[tuple[int, Optional[str], list[ThrottleFlushRecord]]]:
        """Return `(inline_suppressed, inline_last_at, flushes)` or `None` when throttled."""
        mono = time.monotonic() if now_mono is None else float(now_mono)
        iso = (
            datetime.now(timezone.utc).isoformat()
            if now_iso is None
            else str(now_iso)
        )

        bucket = self._buckets.get(key)
        if bucket is not None and (mono - bucket.window_started_at) < self._window_seconds:
            self._buckets.move_to_end(key)
            if bucket.emitted_in_window < self._burst_limit:
                inline_suppressed = bucket.suppressed_since_last
                inline_last_at = bucket.suppressed_last_at
                bucket.emitted_in_window += 1
                bucket.identity_state = identity_state
                bucket.suppressed_since_last = 0
                bucket.suppressed_last_at = None
                return inline_suppressed, inline_last_at, []

            bucket.suppressed_since_last += 1
            bucket.last_suppressed_mono = mono
            bucket.suppressed_last_at = iso
            return None

        flushes: list[ThrottleFlushRecord] = []
        inline_suppressed = 0
        inline_last_at: Optional[str] = None

        if bucket is not None:
            self._buckets.move_to_end(key)
            if bucket.suppressed_since_last > 0:
                if (mono - bucket.last_suppressed_mono) < self._window_seconds:
                    inline_suppressed = bucket.suppressed_since_last
                    inline_last_at = bucket.suppressed_last_at
                else:
                    flushes.append(
                        ThrottleFlushRecord(
                            agent_id=key[0],
                            tool_name=key[1],
                            identity_state=bucket.identity_state,
                            suppressed_since_last=bucket.suppressed_since_last,
                            suppressed_last_at=bucket.suppressed_last_at or iso,
                        )
                    )
            bucket.window_started_at = mono
            bucket.emitted_in_window = 1
            bucket.identity_state = identity_state
            bucket.suppressed_since_last = 0
            bucket.suppressed_last_at = None

        # Sweep closed windows on other quiet keys (bounded per admission).
        for other_key, st in list(self._buckets.items()):
            if other_key == key or (mono - st.window_started_at) < self._window_seconds:
                continue
            if st.suppressed_since_last > 0:
                if len(flushes) >= self._max_flushes:
                    continue
                flushes.append(
                    ThrottleFlushRecord(
                        agent_id=other_key[0],
                        tool_name=other_key[1],
                        identity_state=st.identity_state,
                        suppressed_since_last=st.suppressed_since_last,
                        suppressed_last_at=st.suppressed_last_at or iso,
                    )
                )
            del self._buckets[other_key]

        if bucket is None:
            while len(self._buckets) >= self._max_keys:
                evicted_key, evicted_st = self._buckets.popitem(last=False)
                if evicted_st.suppressed_since_last > 0 and len(flushes) < self._max_flushes:
                    flushes.append(
                        ThrottleFlushRecord(
                            agent_id=evicted_key[0],
                            tool_name=evicted_key[1],
                            identity_state=evicted_st.identity_state,
                            suppressed_since_last=evicted_st.suppressed_since_last,
                            suppressed_last_at=evicted_st.suppressed_last_at or iso,
                        )
                    )
            self._buckets[key] = _ThrottleBucket(
                window_started_at=mono,
                emitted_in_window=1,
                identity_state=identity_state,
            )

        return inline_suppressed, inline_last_at, flushes


bound_rejection_throttle = BoundRejectionThrottle()


def resolve_verified_audit_identity(ctx: Any) -> tuple[str, str]:
    """Extract caller-proven `(agent_id, identity_state)` from `ctx`.

    Never inspects tool `arguments` or persists `client_session_id`. Rejects:
    - missing / overlong `bound_agent_id`
    - `server_inferred` bindings (IP:UA sticky cache, onboard pin, unverified
      PATH-0 `agent_uuid_passthrough`) unless `credential_proof_uuid` matches
    - `identity_result` carrying `error`, `resume_failed`, `ephemeral`, or
      `created_via == 'dispatch'`.
    """
    if ctx is None:
        return UNAUTHENTICATED_AGENT_ID, "unresolved"

    bound_id = getattr(ctx, "bound_agent_id", None)
    identity_result = getattr(ctx, "identity_result", None)

    try:
        from src.mcp_handlers.context import (
            get_context_resolved_agent_id,
            get_credential_proof_uuid,
            get_session_proof_origin,
        )

        proof_origin = get_session_proof_origin()
        cred_uuid = get_credential_proof_uuid()
        if not bound_id and identity_result is None:
            bound_id = get_context_resolved_agent_id()
    except Exception:
        proof_origin = None
        cred_uuid = None

    if not isinstance(bound_id, str) or not bound_id or len(bound_id) > 128:
        return UNAUTHENTICATED_AGENT_ID, "unresolved"

    if proof_origin == "server_inferred" and cred_uuid != bound_id:
        return UNAUTHENTICATED_AGENT_ID, "unresolved"

    if isinstance(identity_result, Mapping):
        if (
            identity_result.get("error")
            or identity_result.get("resume_failed")
            or identity_result.get("ephemeral")
            or identity_result.get("created_via") == "dispatch"
        ):
            return UNAUTHENTICATED_AGENT_ID, "unresolved"
        if identity_result.get("source") == "agent_uuid_passthrough" and cred_uuid != bound_id:
            return UNAUTHENTICATED_AGENT_ID, "unresolved"
        resolved_uuid = identity_result.get("agent_uuid")
        if resolved_uuid is not None and str(resolved_uuid) != bound_id:
            return UNAUTHENTICATED_AGENT_ID, "unresolved"

    return bound_id, "bound"


def sanitize_tool_name(name: Any) -> str:
    """Allowlist `name` against registered Pydantic schemas and tool aliases."""
    if not isinstance(name, str) or not name or len(name) > 64:
        return "<unknown>"
    try:
        from src.mcp_handlers.tool_stability import resolve_tool_alias

        canonical, alias_info = resolve_tool_alias(name)
        if alias_info is not None and isinstance(canonical, str) and canonical:
            return canonical[:64]
    except Exception:
        canonical = name

    try:
        from src.tool_schemas import get_pydantic_schemas

        if canonical in get_pydantic_schemas():
            return canonical
    except Exception:
        pass
    return "<unknown>"


def sanitize_bound_field(schema_model: Any, loc: Any) -> str:
    """Map Pydantic `loc` to a declared schema field name or `<extra>`.

    Never echoes caller-supplied undeclared top-level keys or nested mapping keys.
    """
    if not isinstance(loc, (tuple, list)) or not loc:
        return "<unknown>"
    first = str(loc[0])
    if first == "__root__":
        return "<extra>"

    declared = set(getattr(schema_model, "model_fields", None) or ())
    if first not in declared:
        return "<extra>"

    if first == "initial_state" and len(loc) >= 2:
        second = str(loc[1])
        try:
            from src.mcp_handlers.schemas.core import BootstrapStateParams

            if second in BootstrapStateParams.model_fields:
                return f"initial_state.{second}"
        except Exception:
            pass
        return "initial_state.<extra>"

    return first


def extract_bound_rejection_summary(
    error: Any,
    *,
    schema_model: Any = None,
) -> Optional[dict[str, Any]]:
    """Summarize `metadata_bounds_exceeded` errors from a Pydantic `ValidationError`.

    Returns `None` when the `ValidationError` contains no storage-hygiene bound
    violations (e.g. ordinary missing-parameter or enum errors).
    """
    try:
        raw_errors = error.errors()
    except Exception:
        return None
    if not raw_errors:
        return None

    reason_counts: dict[str, int] = {}
    fields: set[str] = set()
    violation_count = 0

    for err in raw_errors:
        if not isinstance(err, Mapping):
            continue
        if err.get("type") != "metadata_bounds_exceeded":
            continue
        violation_count += 1
        ctx_map = err.get("ctx")
        raw_code = ctx_map.get("reason_code") if isinstance(ctx_map, Mapping) else None
        code = raw_code if raw_code in BOUND_REASON_CODES else "other_bounds"
        reason_counts[code] = reason_counts.get(code, 0) + 1
        fields.add(sanitize_bound_field(schema_model, err.get("loc")))

    if violation_count == 0:
        return None

    return {
        "violation_count": violation_count,
        "reason_codes": {k: reason_counts[k] for k in sorted(reason_counts)},
        "fields": sorted(fields)[:_MAX_RECORDED_FIELDS],
    }


async def record_excerpt_redacted_audit(
    *,
    agent_id: str,
    categories: Mapping[str, Any],
    epistemic_class: Optional[str] = None,
) -> bool:
    """Persist one `ledger_hygiene.excerpt_redacted` row to `audit.events` (fail-open)."""
    try:
        if not isinstance(agent_id, str) or not agent_id or len(agent_id) > 128:
            return False
        clean_cats: dict[str, int] = {}
        for cat in REDACTION_CATEGORIES:
            raw_val = categories.get(cat, 0)
            if isinstance(raw_val, bool):
                continue
            try:
                ival = int(raw_val)
            except (TypeError, ValueError):
                continue
            if ival > 0:
                clean_cats[cat] = ival
        if not clean_cats:
            return False

        safe_class = (
            epistemic_class
            if epistemic_class in _ALLOWED_EPISTEMIC_CLASSES
            else "agent_report"
        )
        payload = {
            "schema": LEDGER_HYGIENE_SCHEMA,
            "epistemic_class": safe_class,
            "total_redactions": sum(clean_cats.values()),
            "categories": clean_cats,
        }
        from src.db import get_db

        db = get_db()
        if db is None:
            return False
        return bool(
            await db.append_audit_event(
                AuditEvent(
                    ts=datetime.now(timezone.utc),
                    event_id=str(uuid.uuid4()),
                    event_type=EXCERPT_REDACTED_EVENT,
                    agent_id=agent_id,
                    session_id=None,
                    confidence=1.0,
                    payload=payload,
                )
            )
        )
    except Exception as exc:
        logger.debug("ledger_hygiene excerpt_redacted audit skipped: %s", exc)
        return False


def prepare_bound_rejected_events(
    *,
    tool_name: Any,
    ctx: Any,
    summary: Mapping[str, Any],
    throttle: BoundRejectionThrottle = bound_rejection_throttle,
) -> Optional[list[tuple[str, dict[str, Any]]]]:
    """Synchronously sanitize and throttle bound-rejection events before task spawn."""
    safe_tool = sanitize_tool_name(tool_name)
    agent_id, identity_state = resolve_verified_audit_identity(ctx)

    raw_reasons = summary.get("reason_codes")
    if not isinstance(raw_reasons, Mapping):
        return None
    clean_reasons: dict[str, int] = {}
    for key, val in raw_reasons.items():
        if isinstance(val, bool):
            continue
        try:
            ival = int(val)
        except (TypeError, ValueError):
            continue
        if ival <= 0:
            continue
        code = key if key in BOUND_REASON_CODES else "other_bounds"
        clean_reasons[code] = clean_reasons.get(code, 0) + ival
    if not clean_reasons:
        return None

    admitted = throttle.admit(
        (agent_id, safe_tool),
        identity_state=identity_state,
    )
    if admitted is None:
        return None

    inline_suppressed, inline_last_at, flushes = admitted
    rows: list[tuple[str, dict[str, Any]]] = []
    for flush in flushes:
        rows.append((
            flush.agent_id,
            {
                "schema": LEDGER_HYGIENE_SCHEMA,
                "resolution_source": "throttle_flush",
                "tool_name": flush.tool_name,
                "identity_state": flush.identity_state,
                "suppressed_since_last": int(flush.suppressed_since_last),
                "suppressed_last_at": flush.suppressed_last_at,
            },
        ))

    raw_fields = summary.get("fields") or ()
    clean_fields = [
        str(f)[:64]
        for f in raw_fields
        if isinstance(f, str) and f
    ][:_MAX_RECORDED_FIELDS]

    violation_count = max(
        sum(clean_reasons.values()),
        int(summary.get("violation_count") or 0),
    )
    payload: dict[str, Any] = {
        "schema": LEDGER_HYGIENE_SCHEMA,
        "tool_name": safe_tool,
        "identity_state": identity_state,
        "violation_count": violation_count,
        "reason_codes": {k: clean_reasons[k] for k in sorted(clean_reasons)},
        "fields": clean_fields,
    }
    if inline_suppressed > 0:
        payload["suppressed_since_last"] = int(inline_suppressed)
        if inline_last_at:
            payload["suppressed_last_at"] = inline_last_at

    rows.append((agent_id, payload))
    return rows


async def _persist_prepared_bound_rejected_rows(
    rows: list[tuple[str, dict[str, Any]]],
) -> bool:
    try:
        from src.db import get_db

        db = get_db()
        if db is None:
            return False
        wrote_any = False
        now = datetime.now(timezone.utc)
        for agent_id, payload in rows:
            ok = await db.append_audit_event(
                AuditEvent(
                    ts=now,
                    event_id=str(uuid.uuid4()),
                    event_type=BOUND_REJECTED_EVENT,
                    agent_id=agent_id,
                    session_id=None,
                    confidence=1.0,
                    payload=payload,
                )
            )
            wrote_any = wrote_any or bool(ok)
        return wrote_any
    except Exception as exc:
        logger.debug("ledger_hygiene bound_rejected audit skipped: %s", exc)
        return False


async def record_bound_rejected_audit(
    *,
    tool_name: Any,
    ctx: Any,
    summary: Mapping[str, Any],
    throttle: BoundRejectionThrottle = bound_rejection_throttle,
) -> bool:
    """Persist throttled `ledger_hygiene.bound_rejected` row(s) to `audit.events` (fail-open)."""
    try:
        rows = prepare_bound_rejected_events(
            tool_name=tool_name,
            ctx=ctx,
            summary=summary,
            throttle=throttle,
        )
        if not rows:
            return False
        return await _persist_prepared_bound_rejected_rows(rows)
    except Exception as exc:
        logger.debug("ledger_hygiene bound_rejected audit skipped: %s", exc)
        return False


def _schedule_background_audit(coro_factory, *, task_name: str) -> None:
    """Schedule a fire-and-forget audit coroutine when an event loop is running."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    try:
        from src.background_tasks import create_tracked_task

        create_tracked_task(coro_factory(), name=task_name)
    except Exception as exc:
        logger.debug("Could not schedule %s: %s", task_name, exc)


def schedule_excerpt_redacted_audit(
    *,
    agent_id: str,
    categories: Mapping[str, Any],
    epistemic_class: Optional[str] = None,
) -> None:
    """Fire-and-forget wrapper for `record_excerpt_redacted_audit`. Never raises."""
    if not categories:
        return
    _schedule_background_audit(
        lambda: record_excerpt_redacted_audit(
            agent_id=agent_id,
            categories=dict(categories),
            epistemic_class=epistemic_class,
        ),
        task_name="ledger_hygiene_excerpt_redacted",
    )


def schedule_bound_rejected_audit(
    *,
    tool_name: Any,
    ctx: Any,
    error: Any,
    schema_model: Any = None,
    throttle: BoundRejectionThrottle = bound_rejection_throttle,
) -> None:
    """Fire-and-forget wrapper for `record_bound_rejected_audit`. Never raises.

    Throttles synchronously before creating a background task so unauthenticated
    validation floods cannot spawn unbounded asyncio tasks.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    try:
        summary = extract_bound_rejection_summary(error, schema_model=schema_model)
        if summary is None:
            return
        rows = prepare_bound_rejected_events(
            tool_name=tool_name,
            ctx=ctx,
            summary=summary,
            throttle=throttle,
        )
        if not rows:
            return
        from src.background_tasks import create_tracked_task

        create_tracked_task(
            _persist_prepared_bound_rejected_rows(rows),
            name="ledger_hygiene_bound_rejected",
        )
    except Exception as exc:
        logger.debug("Could not schedule ledger_hygiene_bound_rejected: %s", exc)
