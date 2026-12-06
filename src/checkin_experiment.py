"""Live-session variant assignment and observational telemetry for check-ins (#3460 step 2).

Implements item 5 of ``cirwel/unitares#3460`` (*Check-ins: record, not grade*),
sequenced before any wording or reply change:

1. Deterministic assignment of live sessions to stable variants, scoped by an
   explicit ``experiment_id`` so consecutive experiment stages never pool.
2. Exposure recording across tool-discovery surfaces (``tools/list``,
   ``GET /v1/tools``) and session/tool entry points (``start_session`` /
   ``onboard`` and caller-session-attributed calls), counting exposed sessions
   **including those that make zero check-in calls** while refusing to fabricate
   sessions from shared loopback fingerprints or transport-injected fallbacks.
3. Post-execution check-in and forecast-mint observation to ``audit.events``,
   recording minted ``prediction_id`` deadlines (``due_at``) and whether
   computed actionable advice reached the served reply, with **zero change** to
   check-in replies, tool descriptions, schemas, or the ``SH1`` EISV estimator.
"""

from __future__ import annotations

import asyncio
from collections import Counter, OrderedDict
from collections.abc import Iterable, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
import re
from typing import Any, Iterator, Optional
import uuid

from src.logging_utils import get_logger

logger = get_logger(__name__)

EXPOSURE_EVENT_TYPE = "checkin_experiment.exposure.v1"
EXPOSURE_SCHEMA = "checkin_experiment.exposure.v1"

CHECKIN_EVENT_TYPE = "checkin_experiment.checkin.v1"
CHECKIN_SCHEMA = "checkin_experiment.checkin.v1"

FORECAST_EVENT_TYPE = "checkin_experiment.forecast_minted.v1"
FORECAST_SCHEMA = "checkin_experiment.forecast_minted.v1"

DEFAULT_EXPERIMENT_ID = "checkin-record-not-grade-3460-step2"
DEFAULT_VARIANT_SPEC = "control:50,candidate:50"

# Step 2 pins both dimensions to the shipped #3457 baseline on every arm
# ("Variant assignment and metrics (item 5), with no reply change").
STEP2_WORDING_VARIANT = "baseline"
STEP2_REPLY_VARIANT = "receipt_v1"

_RECOVERY_RISK_CEILING = 0.40
_DEFAULT_PREDICTION_TTL_SECONDS = 3600.0

_EXPERIMENT_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,96}$")
_VARIANT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
_DISABLED_VALUES = frozenset({"0", "false", "off", "none", "disabled"})
_MAX_WEIGHT = 10_000

_EVENT_NAMESPACE = uuid.UUID("c43460f2-9d74-4b2e-8a6b-1f925c0e3460")
_ASSIGNMENT_CACHE_MAX = 4_096
_EXPOSURE_DEDUP_MAX = 8_192

# Maps (experiment_id, agent_id) -> (csid_ref, transport_ref) most recently
# observed for that agent so calls arriving without an explicit client_session_id
# (e.g. onboard's outer tool_usage wrapper or explicit-UUID REST calls) attach
# to the agent's active session without bleeding across distinct X-Session-IDs.
_AGENT_SESSION_REFS: OrderedDict[tuple[str, str], tuple[str, Optional[str]]] = OrderedDict()
# Maps (experiment_id, lookup_token) -> (assignment_key, assignment_key_kind)
# start_session keeps the exact same assignment key after onboarding.
_SESSION_ASSIGNMENT_KEYS: OrderedDict[tuple[str, str], tuple[str, str]] = OrderedDict()

# Deduplicates exposure writes within one server process; SQL deduplicates
# across restarts by canonical session key.
_RECORDED_EXPOSURES: OrderedDict[tuple[str, str, Optional[str]], None] = OrderedDict()

# In-memory diagnostic counter for stateless listings carrying no session or
# agent identifier (never emitted as synthetic sessions).
_UNATTRIBUTED_SURFACE_COUNTS: Counter[str] = Counter()

_WARNED_CONFIGS: set[tuple[str, str]] = set()


@dataclass(frozen=True)
class CheckinVariantSpec:
    """One arm in a check-in framing/reply experiment."""

    name: str
    weight: int = 50
    wording: str = STEP2_WORDING_VARIANT
    reply: str = STEP2_REPLY_VARIANT


@dataclass(frozen=True)
class CheckinExperimentConfig:
    """Resolved experiment configuration for the active process."""

    enabled: bool
    experiment_id: str
    variants: tuple[CheckinVariantSpec, ...]

    @property
    def total_weight(self) -> int:
        return sum(v.weight for v in self.variants)


@dataclass(frozen=True)
class SessionVariantAssignment:
    """Deterministic variant assignment for one live session."""

    experiment_id: str
    variant: str
    wording_variant: str
    reply_variant: str
    assignment_key: str
    assignment_key_kind: str
    agent_id: Optional[str]
    session_ref: Optional[str]
    transport_session_ref: Optional[str]


@dataclass
class PendingCheckinObservation:
    """Prepared check-in facts awaiting final post-envelope reply inspection."""

    agent_id: str
    session_ref: Optional[str]
    transport_session_ref: Optional[str]
    checkpoint_id: Optional[str]
    attempt_id: Optional[str]
    epistemic_class: str
    has_tool_evidence: bool
    actionable_computed: bool
    actionable_reasons: tuple[str, ...]
    effective_action: str
    raw_action: str
    sub_action: Optional[str]
    enforced_gate: bool
    prediction_id: Optional[str]
    prediction_minted_at: Optional[datetime]
    prediction_due_at: Optional[datetime]
    prediction_ttl_seconds: Optional[float]


@dataclass
class _CheckinDispatchScope:
    invoked_tool: str
    pending: Optional[PendingCheckinObservation] = None


_checkin_dispatch_scope: ContextVar[Optional[_CheckinDispatchScope]] = ContextVar(
    "unitares_checkin_dispatch_scope",
    default=None,
)


def reset_experiment_state_for_tests() -> None:
    """Clear in-process caches and counters between unit tests."""
    _AGENT_SESSION_REFS.clear()
    _SESSION_ASSIGNMENT_KEYS.clear()
    _RECORDED_EXPOSURES.clear()
    _UNATTRIBUTED_SURFACE_COUNTS.clear()
    _WARNED_CONFIGS.clear()


def unattributed_surface_counts() -> dict[str, int]:
    """Return counts of discovery listings that carried no session identifier."""
    return dict(_UNATTRIBUTED_SURFACE_COUNTS)


def _warn_once(kind: str, detail: str) -> None:
    key = (kind, detail[:120])
    if key in _WARNED_CONFIGS:
        return
    if len(_WARNED_CONFIGS) >= 64:
        _WARNED_CONFIGS.clear()
    _WARNED_CONFIGS.add(key)
    logger.warning("[CHECKIN_EXPERIMENT] %s: %s", kind, detail)


def parse_variant_specs(raw: str) -> tuple[CheckinVariantSpec, ...]:
    """Parse ``name[:weight],...`` into Step 2 variant specifications.

    Step 2 pins ``wording='baseline'`` and ``reply='receipt_v1'`` on every arm
    so variant assignment and metrics validate with zero reply/wording change.
    """
    if not isinstance(raw, str) or not raw.strip():
        raise ValueError("variant spec must be a non-empty comma-separated string")
    parsed: list[CheckinVariantSpec] = []
    seen: set[str] = set()
    for part in raw.split(","):
        item = part.strip()
        if not item:
            raise ValueError("empty entry in variant spec")
        if ":" in item:
            name_part, weight_part = item.split(":", 1)
            name = name_part.strip().lower()
            try:
                weight = int(weight_part.strip())
            except ValueError as exc:
                raise ValueError(f"invalid weight for arm {name!r}") from exc
        else:
            name = item.lower()
            weight = 50
        if not _VARIANT_NAME_RE.fullmatch(name):
            raise ValueError(f"invalid variant arm name {name!r}")
        if name in seen:
            raise ValueError(f"duplicate variant arm name {name!r}")
        if not (1 <= weight <= _MAX_WEIGHT):
            raise ValueError(f"variant weight for {name!r} must be in 1..{_MAX_WEIGHT}")
        seen.add(name)
        parsed.append(
            CheckinVariantSpec(
                name=name,
                weight=weight,
                wording=STEP2_WORDING_VARIANT,
                reply=STEP2_REPLY_VARIANT,
            )
        )
    if not parsed:
        raise ValueError("at least one variant arm is required")
    return tuple(parsed)


def resolve_experiment_config() -> CheckinExperimentConfig:
    """Resolve ``UNITARES_CHECKIN_EXPERIMENT_ID`` and ``_VARIANTS`` safely."""
    raw_id = os.getenv("UNITARES_CHECKIN_EXPERIMENT_ID", DEFAULT_EXPERIMENT_ID).strip()
    raw_variants = os.getenv("UNITARES_CHECKIN_EXPERIMENT_VARIANTS", DEFAULT_VARIANT_SPEC).strip()
    if not raw_id or raw_id.lower() in _DISABLED_VALUES:
        return CheckinExperimentConfig(enabled=False, experiment_id="", variants=())
    if not _EXPERIMENT_ID_RE.fullmatch(raw_id):
        _warn_once("invalid_experiment_id", f"{raw_id[:48]!r}; disabling telemetry")
        return CheckinExperimentConfig(enabled=False, experiment_id="", variants=())
    try:
        variants = parse_variant_specs(raw_variants)
    except ValueError as exc:
        _warn_once("invalid_variants", f"{exc}; falling back to {DEFAULT_VARIANT_SPEC!r}")
        variants = parse_variant_specs(DEFAULT_VARIANT_SPEC)
    return CheckinExperimentConfig(
        enabled=True,
        experiment_id=raw_id,
        variants=variants,
    )


def assign_checkin_variant(
    experiment_id: str,
    assignment_key: str,
    variants: tuple[CheckinVariantSpec, ...],
) -> CheckinVariantSpec:
    """Deterministically assign ``assignment_key`` to one arm under ``experiment_id``."""
    if not variants:
        raise ValueError("variants must be non-empty")
    if not experiment_id or not assignment_key:
        raise ValueError("experiment_id and assignment_key must be non-empty")
    total = sum(v.weight for v in variants)
    material = f"unitares.checkin_experiment.v1\x00{experiment_id}\x00{assignment_key}".encode("utf-8")
    bucket = int.from_bytes(hashlib.sha256(material).digest()[:8], "big") % total
    cursor = 0
    for spec in variants:
        cursor += spec.weight
        if bucket < cursor:
            return spec
    return variants[-1]  # pragma: no cover - unreachable when total > 0


def _canonical_uuid(value: Any) -> Optional[str]:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return str(uuid.UUID(value.strip()))
    except (ValueError, TypeError, AttributeError):
        return None


def _domain_digest(prefix: str, domain: bytes, raw: str) -> str:
    digest = hashlib.sha256(domain + b"\x00" + raw.encode("utf-8")).hexdigest()[:24]
    return f"{prefix}:{digest}"


def transport_session_digest(signals: Any = None) -> Optional[str]:
    """Return a non-credential digest for an explicit transport session header.

    Only ``X-Session-ID`` and ``Mcp-Session-Id`` identify one live session at
    the transport layer. ``ip_ua_fingerprint``, ``X-Client-Id``, and static
    OAuth client IDs are shared across concurrent sessions of the same client
    and are deliberately ignored here.
    """
    from src.mcp_handlers.context import get_mcp_session_id, get_session_signals
    from src.mcp_handlers.identity.session import normalize_client_session_id

    active = signals if signals is not None else get_session_signals()
    x_sid = normalize_client_session_id(getattr(active, "x_session_id", None) if active else None)
    if x_sid:
        return _domain_digest("xsid", b"unitares.checkin_exp.x_session_id.v1", x_sid)

    mcp_raw = (getattr(active, "mcp_session_id", None) if active else None) or get_mcp_session_id()
    mcp_sid = normalize_client_session_id(mcp_raw)
    if mcp_sid:
        return _domain_digest("mcpsid", b"unitares.checkin_exp.mcp_session_id.v1", mcp_sid)
    return None


def _session_audit_ref(raw_session_id: Any, *, trusted_minted: bool = False) -> Optional[str]:
    """Return the canonical ``audit_reference`` matching ``audit.tool_usage.session_id``."""
    from src.mcp_handlers.context import get_csid_transport_injected
    from src.mcp_handlers.identity.session import normalize_client_session_id
    from src.mcp_handlers.identity.stable_session import audit_reference

    if not trusted_minted and get_csid_transport_injected():
        return None
    normalized = normalize_client_session_id(raw_session_id)
    if not normalized:
        return None
    if normalized.startswith(("csid:", "xsid:", "mcpsid:")):
        return normalized
    return audit_reference(normalized)


def _assignment_key_for_session_ref(prefix: str, session_ref: str) -> str:
    """Opaque assignment key safe for ``audit.events.payload`` regardless of session format."""
    if session_ref.startswith(("csid:", "xsid:", "mcpsid:")):
        return f"{prefix}:{session_ref}"
    return _domain_digest(prefix, b"unitares.checkin_exp.session_ref.v1", session_ref)


def _lru_put(store: OrderedDict, key: Any, value: Any, max_size: int) -> None:
    if key in store:
        store.move_to_end(key)
    store[key] = value
    while len(store) > max_size:
        store.popitem(last=False)


def _lookup_cached_assignment(
    experiment_id: str, lookup_tokens: Iterable[str]
) -> Optional[tuple[str, str]]:
    for token in lookup_tokens:
        cache_key = (experiment_id, token)
        cached = _SESSION_ASSIGNMENT_KEYS.get(cache_key)
        if cached is not None:
            _SESSION_ASSIGNMENT_KEYS.move_to_end(cache_key)
            return cached
    return None


def resolve_session_assignment(
    *,
    agent_id: Any = None,
    session_id: Any = None,
    minted_session_id: Any = None,
    pre_resolved_session_ref: Optional[str] = None,
    pre_resolved_transport_ref: Optional[str] = None,
    signals: Any = None,
    config: Optional[CheckinExperimentConfig] = None,
) -> Optional[SessionVariantAssignment]:
    """Resolve and memoize a live session's deterministic variant assignment.

    Returns ``None`` when the experiment is disabled or the request carries no
    session-identifying signal (e.g. a stateless loopback ``tools/list`` before
    ``start_session``).
    """
    cfg = config or resolve_experiment_config()
    if not cfg.enabled or not cfg.variants:
        return None

    valid_agent = _canonical_uuid(agent_id)
    transport_ref = (
        pre_resolved_transport_ref
        if pre_resolved_transport_ref is not None
        else transport_session_digest(signals)
    )
    if pre_resolved_session_ref is not None:
        csid_ref = pre_resolved_session_ref
    elif minted_session_id is not None:
        csid_ref = _session_audit_ref(minted_session_id, trusted_minted=True)
    else:
        csid_ref = _session_audit_ref(session_id, trusted_minted=False)

    if valid_agent and csid_ref:
        _lru_put(
            _AGENT_SESSION_REFS,
            (cfg.experiment_id, valid_agent),
            (csid_ref, transport_ref),
            _ASSIGNMENT_CACHE_MAX,
        )
    elif valid_agent and not csid_ref:
        saved = _AGENT_SESSION_REFS.get((cfg.experiment_id, valid_agent))
        if saved is not None:
            saved_csid, saved_transport = saved
            if transport_ref is None or transport_ref == saved_transport:
                csid_ref = saved_csid

    tokens: list[str] = []
    if transport_ref:
        tokens.append(f"transport:{transport_ref}")
    if csid_ref:
        tokens.append(_assignment_key_for_session_ref("csid", csid_ref))
    if valid_agent:
        tokens.append(f"agent:{valid_agent}")

    if not tokens:
        return None

    resolved = _lookup_cached_assignment(cfg.experiment_id, tokens)
    if resolved is None:
        if transport_ref:
            resolved = (f"transport:{transport_ref}", "transport_session")
        elif valid_agent:
            resolved = (f"agent:{valid_agent}", "agent_uuid")
        else:
            assert csid_ref is not None
            resolved = (_assignment_key_for_session_ref("csid", csid_ref), "caller_session")

    assignment_key, assignment_key_kind = resolved
    for token in tokens:
        _lru_put(_SESSION_ASSIGNMENT_KEYS, (cfg.experiment_id, token), resolved, _ASSIGNMENT_CACHE_MAX)

    spec = assign_checkin_variant(cfg.experiment_id, assignment_key, cfg.variants)
    return SessionVariantAssignment(
        experiment_id=cfg.experiment_id,
        variant=spec.name,
        wording_variant=spec.wording,
        reply_variant=spec.reply,
        assignment_key=assignment_key,
        assignment_key_kind=assignment_key_kind,
        agent_id=valid_agent,
        session_ref=csid_ref or transport_ref,
        transport_session_ref=transport_ref,
    )


async def persist_experiment_audit_events(events: list[dict[str, Any]]) -> bool:
    """Persist prepared ``audit.events`` rows via ``db.append_audit_event`` (fail-open).

    Skips quietly when PostgreSQL is uninitialized (e.g. unit tests without a
    live pool) and never calls ``db.init()`` from background telemetry.
    """
    if not events:
        return False
    try:
        from src.db import get_db
        from src.db.base import AuditEvent

        db = get_db()
        if db is None or getattr(db, "_pool", None) is None:
            return False
        wrote_any = False
        for row in events:
            ok = await db.append_audit_event(
                AuditEvent(
                    ts=row["ts"],
                    event_id=row["event_id"],
                    event_type=row["event_type"],
                    agent_id=row.get("agent_id"),
                    session_id=row.get("session_id"),
                    confidence=1.0,
                    payload=row["payload"],
                )
            )
            wrote_any = wrote_any or bool(ok)
        return wrote_any
    except Exception as exc:
        logger.debug("[CHECKIN_EXPERIMENT] audit write skipped: %s", exc)
        return False


def _schedule_audit_events(events: list[dict[str, Any]], *, task_name: str) -> None:
    if not events:
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    try:
        from src.background_tasks import create_tracked_task

        create_tracked_task(persist_experiment_audit_events(events), name=task_name)
    except Exception as exc:
        logger.debug("[CHECKIN_EXPERIMENT] could not schedule %s: %s", task_name, exc)


def prepare_exposure_event(
    assignment: SessionVariantAssignment,
    *,
    exposure_surface: str,
    now: Optional[datetime] = None,
    deduplicate: bool = True,
) -> Optional[dict[str, Any]]:
    """Build one ``checkin_experiment.exposure.v1`` event, deduplicated per session."""
    dedup_session = assignment.session_ref or assignment.assignment_key
    dedup_key = (assignment.experiment_id, dedup_session, assignment.agent_id)
    if deduplicate and dedup_key in _RECORDED_EXPOSURES:
        _RECORDED_EXPOSURES.move_to_end(dedup_key)
        return None
    if deduplicate:
        _lru_put(_RECORDED_EXPOSURES, dedup_key, None, _EXPOSURE_DEDUP_MAX)

    ts = now or datetime.now(timezone.utc)
    event_id = str(
        uuid.uuid5(
            _EVENT_NAMESPACE,
            f"exposure\x00{assignment.experiment_id}\x00{dedup_session}\x00{assignment.agent_id or ''}",
        )
    )
    payload: dict[str, Any] = {
        "schema": EXPOSURE_SCHEMA,
        "experiment_id": assignment.experiment_id,
        "variant": assignment.variant,
        "wording_variant": assignment.wording_variant,
        "reply_variant": assignment.reply_variant,
        "assignment_key": assignment.assignment_key,
        "assignment_key_kind": assignment.assignment_key_kind,
        "exposure_surface": exposure_surface[:64],
    }
    if assignment.transport_session_ref:
        payload["transport_session_ref"] = assignment.transport_session_ref
    return {
        "ts": ts,
        "event_id": event_id,
        "event_type": EXPOSURE_EVENT_TYPE,
        "agent_id": assignment.agent_id,
        "session_id": assignment.session_ref,
        "payload": payload,
    }


def record_surface_listing_exposure(
    surface: str,
    *,
    listed_names: Optional[Iterable[Any]] = None,
    signals: Any = None,
) -> Optional[dict[str, Any]]:
    """Record session exposure when ``tools/list`` or ``GET /v1/tools`` advertises check-ins."""
    try:
        if listed_names is not None:
            names = {str(n) for n in listed_names if n}
            if "sync_state" not in names and "process_agent_update" not in names:
                return None
        from src.mcp_handlers.context import (
            get_context_client_session_id,
            get_context_resolved_agent_id,
        )

        assignment = resolve_session_assignment(
            agent_id=get_context_resolved_agent_id(),
            session_id=get_context_client_session_id(),
            signals=signals,
        )
        if assignment is None:
            cfg = resolve_experiment_config()
            if cfg.enabled:
                _UNATTRIBUTED_SURFACE_COUNTS[surface[:64]] += 1
            return None
        event = prepare_exposure_event(assignment, exposure_surface=surface)
        if event is not None:
            _schedule_audit_events([event], task_name="checkin_experiment_exposure")
        return event
    except Exception as exc:
        logger.debug("[CHECKIN_EXPERIMENT] listing exposure skipped: %s", exc)
        return None


def note_onboard_exposure(
    *,
    agent_id: Any,
    minted_session_id: Any = None,
    signals: Any = None,
) -> Optional[dict[str, Any]]:
    """Record session exposure when ``start_session`` / ``onboard`` binds a session."""
    try:
        valid_agent = _canonical_uuid(agent_id)
        if not valid_agent:
            return None
        assignment = resolve_session_assignment(
            agent_id=valid_agent,
            minted_session_id=minted_session_id,
            signals=signals,
        )
        if assignment is None:
            return None
        event = prepare_exposure_event(assignment, exposure_surface="onboard")
        if event is not None:
            _schedule_audit_events([event], task_name="checkin_experiment_exposure")
        return event
    except Exception as exc:
        logger.debug("[CHECKIN_EXPERIMENT] onboard exposure skipped: %s", exc)
        return None


def note_dispatched_tool_exposure(
    *,
    tool_name: str,
    agent_id: Any,
    session_id: Any,
    success: bool,
) -> Optional[dict[str, Any]]:
    """Record exposure for a dispatched tool call carrying a real session or agent key."""
    try:
        if not tool_name or tool_name.startswith("lease."):
            return None
        valid_agent = _canonical_uuid(agent_id)
        # Do not count unauthenticated failures with no resolved agent and no
        # caller-asserted session as exposed sessions.
        if not success and not valid_agent:
            csid_ref = _session_audit_ref(session_id, trusted_minted=False)
            if not csid_ref:
                return None
        assignment = resolve_session_assignment(
            agent_id=valid_agent,
            session_id=session_id,
        )
        if assignment is None:
            return None
        surface = f"tool_call:{tool_name[:48]}"
        event = prepare_exposure_event(assignment, exposure_surface=surface)
        if event is not None:
            _schedule_audit_events([event], task_name="checkin_experiment_exposure")
        return event
    except Exception as exc:
        logger.debug("[CHECKIN_EXPERIMENT] tool exposure skipped: %s", exc)
        return None


def compute_actionable_advice_state(
    result_dict: Optional[Mapping[str, Any]],
    response_data: Optional[Mapping[str, Any]] = None,
) -> tuple[bool, tuple[str, ...], str, str, Optional[str], bool]:
    """Return ``(actionable, reasons, effective_action, raw_action, sub_action, enforced_gate)``."""
    res = result_dict or {}
    resp = response_data or {}

    decision = res.get("decision")
    decision = decision if isinstance(decision, Mapping) else {}
    effective_action = str(decision.get("action") or "proceed").lower()
    raw_sub = decision.get("sub_action")
    sub_action = str(raw_sub).lower() if raw_sub is not None else None

    policy = res.get("policy_evaluation")
    policy = policy if isinstance(policy, Mapping) else {}
    raw_action = str(policy.get("action") or effective_action).lower()

    enforcement = res.get("enforcement")
    enforced_gate = bool(isinstance(enforcement, Mapping) and enforcement.get("applied") is True)

    metrics = res.get("metrics")
    metrics = metrics if isinstance(metrics, Mapping) else {}
    raw_risk = metrics.get("risk_score", res.get("risk_score"))
    try:
        risk_score = float(raw_risk) if raw_risk is not None else None
    except (TypeError, ValueError):
        risk_score = None

    cirs = res.get("cirs")
    void_active = bool(isinstance(cirs, Mapping) and cirs.get("void_active") is True)

    reasons: list[str] = []
    if enforced_gate:
        reasons.append("enforced_gate")
    if effective_action != "proceed":
        reasons.append("non_proceed_effective")
    if raw_action != "proceed":
        reasons.append("non_proceed_raw")
    if sub_action not in (None, "approve"):
        reasons.append("guided_sub_action")
    if (risk_score is not None and risk_score >= _RECOVERY_RISK_CEILING) or void_active:
        reasons.append("recovery_attention")
    if bool(resp.get("review_suggested") or res.get("review_suggested")):
        reasons.append("review_nudge")
    res_loop = res.get("loop_detection")
    resp_loop = resp.get("loop_detection")
    if bool(
        (isinstance(res_loop, Mapping) and res_loop.get("advisory"))
        or (isinstance(resp_loop, Mapping) and resp_loop.get("advisory"))
    ):
        reasons.append("loop_advisory")

    return (
        bool(reasons),
        tuple(reasons),
        effective_action,
        raw_action,
        sub_action,
        enforced_gate,
    )


def inspect_reply_advice_surfaced(
    reply_payload: Optional[Mapping[str, Any]],
    *,
    invoked_tool: str = "sync_state",
) -> tuple[bool, str]:
    """Inspect a serialized reply dict and return ``(advice_surfaced, served_mode)``."""
    if not isinstance(reply_payload, Mapping):
        return False, "unknown"

    schema = reply_payload.get("schema")
    if schema == "sync_state.receipt.v1":
        checkpoint = reply_payload.get("checkpoint")
        if isinstance(checkpoint, Mapping) and checkpoint.get("idempotent_replay") is True:
            return False, "receipt"
        surfaced = any(
            (
                reply_payload.get("action") not in (None, "proceed"),
                reply_payload.get("sub_action") not in (None, "approve"),
                bool(reply_payload.get("reason")),
                bool(reply_payload.get("next_action")),
                bool(reply_payload.get("recovery_hint")),
                bool(reply_payload.get("advice")),
            )
        )
        return surfaced, "receipt"

    if invoked_tool == "sync_state" and (
        "action_summary" in reply_payload
        or "state_summary" in reply_payload
        or "raw_governance" in reply_payload
    ):
        action_summary = reply_payload.get("action_summary")
        action_summary = action_summary if isinstance(action_summary, Mapping) else {}
        state_summary = reply_payload.get("state_summary")
        state_summary = state_summary if isinstance(state_summary, Mapping) else {}
        raw_gov = reply_payload.get("raw_governance")
        raw_gov = raw_gov if isinstance(raw_gov, Mapping) else {}
        raw_policy = raw_gov.get("policy_evaluation")
        raw_policy = raw_policy if isinstance(raw_policy, Mapping) else {}
        raw_loop = raw_gov.get("loop_detection")
        raw_loop = raw_loop if isinstance(raw_loop, Mapping) else {}
        next_action = str(reply_payload.get("next_action") or "")

        opts = reply_payload.get("response_options")
        served_mode = (
            str(opts.get("current"))
            if isinstance(opts, Mapping) and opts.get("current")
            else ("full" if "raw_governance" in reply_payload else "compact")
        )
        surfaced = any(
            (
                (action_summary.get("action") or state_summary.get("action"))
                not in (None, "proceed"),
                (action_summary.get("sub_action") or state_summary.get("sub_action"))
                not in (None, "approve"),
                bool(action_summary.get("reason")),
                bool(reply_payload.get("recovery_hint")),
                "request_review" in next_action,
                next_action.lower().startswith("paused"),
                raw_policy.get("action") not in (None, "proceed"),
                bool(raw_loop.get("advisory")),
            )
        )
        return surfaced, served_mode

    # Canonical process_agent_update payload (compact, minimal, standard, full).
    served_mode = str(reply_payload.get("_mode") or "full")
    decision = reply_payload.get("decision")
    decision = decision if isinstance(decision, Mapping) else {}
    policy = reply_payload.get("policy_evaluation")
    policy = policy if isinstance(policy, Mapping) else {}
    loop_det = reply_payload.get("loop_detection")
    loop_det = loop_det if isinstance(loop_det, Mapping) else {}
    verdict = reply_payload.get("verdict")
    verdict_val = (
        str(verdict.get("value") or verdict.get("verdict") or "").lower()
        if isinstance(verdict, Mapping)
        else str(verdict or "").lower()
    )
    surfaced = any(
        (
            decision.get("action") not in (None, "proceed"),
            decision.get("sub_action") not in (None, "approve"),
            policy.get("action") not in (None, "proceed"),
            bool(reply_payload.get("guidance")),
            bool(reply_payload.get("review_suggested")),
            bool(loop_det.get("advisory")),
            verdict_val in {"caution", "high-risk", "guide", "pause", "reject"},
        )
    )
    return surfaced, served_mode


def _decode_first_payload(result: Any) -> Optional[dict[str, Any]]:
    if isinstance(result, dict):
        return result
    if isinstance(result, (list, tuple)) and result and hasattr(result[0], "text"):
        try:
            parsed = json.loads(result[0].text)
        except Exception:
            return None
        return parsed if isinstance(parsed, dict) else None
    return None


def build_pending_checkin_observation(ctx: Any) -> Optional[PendingCheckinObservation]:
    """Capture non-perturbing check-in & forecast facts from a completed ``UpdateContext``."""
    agent_id = _canonical_uuid(getattr(ctx, "agent_uuid", None) or getattr(ctx, "agent_id", None))
    if not agent_id:
        return None

    receipt = getattr(ctx, "checkpoint_receipt", None)
    if receipt is not None and getattr(receipt, "replayed", False) is True:
        return None
    checkpoint_id = getattr(receipt, "checkpoint_id", None) if receipt is not None else None
    attempt_id = getattr(ctx, "checkpoint_attempt_id", None)

    arguments = getattr(ctx, "arguments", None) or {}
    session_ref = _session_audit_ref(arguments.get("client_session_id"), trusted_minted=False)
    transport_ref = transport_session_digest()

    epistemic_class = str(getattr(ctx, "epistemic_class", None) or "agent_report")
    recent_tools = arguments.get("recent_tool_results")
    has_tool_evidence = bool(isinstance(recent_tools, list) and len(recent_tools) > 0)

    result_dict = getattr(ctx, "result", None) or {}
    response_data = getattr(ctx, "response_data", None) or {}
    (
        actionable,
        reasons,
        effective_action,
        raw_action,
        sub_action,
        enforced_gate,
    ) = compute_actionable_advice_state(result_dict, response_data)

    monitor = getattr(ctx, "monitor", None)
    prediction_id = (
        str(getattr(monitor, "_last_prediction_id", None) or "")
        if monitor is not None
        else str(response_data.get("prediction_id") or "")
    ) or None

    minted_at: Optional[datetime] = None
    due_at: Optional[datetime] = None
    ttl_seconds: Optional[float] = None
    if prediction_id:
        ttl_raw = getattr(monitor, "_prediction_ttl_seconds", _DEFAULT_PREDICTION_TTL_SECONDS)
        try:
            ttl_seconds = float(ttl_raw)
        except (TypeError, ValueError):
            ttl_seconds = _DEFAULT_PREDICTION_TTL_SECONDS
        open_preds = getattr(monitor, "_open_predictions", None)
        rec = open_preds.get(prediction_id) if isinstance(open_preds, Mapping) else None
        epoch = rec.get("created_at_epoch") if isinstance(rec, Mapping) else None
        if isinstance(epoch, (int, float)):
            minted_at = datetime.fromtimestamp(float(epoch), tz=timezone.utc)
        else:
            minted_at = datetime.now(timezone.utc)
        due_at = minted_at + timedelta(seconds=ttl_seconds)

    return PendingCheckinObservation(
        agent_id=agent_id,
        session_ref=session_ref,
        transport_session_ref=transport_ref,
        checkpoint_id=str(checkpoint_id) if checkpoint_id else None,
        attempt_id=str(attempt_id) if attempt_id else None,
        epistemic_class=epistemic_class,
        has_tool_evidence=has_tool_evidence,
        actionable_computed=actionable,
        actionable_reasons=reasons,
        effective_action=effective_action,
        raw_action=raw_action,
        sub_action=sub_action,
        enforced_gate=enforced_gate,
        prediction_id=prediction_id,
        prediction_minted_at=minted_at,
        prediction_due_at=due_at,
        prediction_ttl_seconds=ttl_seconds,
    )


def prepare_checkin_events(
    pending: PendingCheckinObservation,
    *,
    invoked_tool: str,
    final_result: Any,
    now: Optional[datetime] = None,
) -> list[dict[str, Any]]:
    """Build exposure (if not yet emitted), check-in, and forecast-mint audit rows."""
    assignment = resolve_session_assignment(
        agent_id=pending.agent_id,
        pre_resolved_session_ref=pending.session_ref,
        pre_resolved_transport_ref=pending.transport_session_ref,
    )
    if assignment is None:
        return []

    ts = now or datetime.now(timezone.utc)
    events: list[dict[str, Any]] = []

    exposure_ev = prepare_exposure_event(
        assignment,
        exposure_surface=f"checkin:{invoked_tool[:48]}",
        now=ts,
    )
    if exposure_ev is not None:
        events.append(exposure_ev)

    reply_payload = _decode_first_payload(final_result)
    advice_surfaced, served_mode = inspect_reply_advice_surfaced(
        reply_payload, invoked_tool=invoked_tool
    )
    occurrence_key = pending.checkpoint_id or pending.attempt_id or str(uuid.uuid4())
    checkin_event_id = str(
        uuid.uuid5(
            _EVENT_NAMESPACE,
            f"checkin\x00{assignment.experiment_id}\x00{pending.agent_id}\x00{occurrence_key}",
        )
    )
    checkin_payload: dict[str, Any] = {
        "schema": CHECKIN_SCHEMA,
        "experiment_id": assignment.experiment_id,
        "variant": assignment.variant,
        "wording_variant": assignment.wording_variant,
        "reply_variant": assignment.reply_variant,
        "invoked_tool": invoked_tool[:48],
        "served_mode": served_mode[:32],
        "epistemic_class": pending.epistemic_class,
        "has_tool_evidence": pending.has_tool_evidence,
        "actionable_computed": pending.actionable_computed,
        "actionable_reasons": list(pending.actionable_reasons),
        "advice_surfaced": advice_surfaced,
        "effective_action": pending.effective_action,
        "raw_action": pending.raw_action,
        "enforced_gate": pending.enforced_gate,
    }
    if pending.sub_action is not None:
        checkin_payload["sub_action"] = pending.sub_action
    if pending.checkpoint_id is not None:
        checkin_payload["checkpoint_id"] = pending.checkpoint_id
    if pending.prediction_id is not None:
        checkin_payload["prediction_id"] = pending.prediction_id

    events.append(
        {
            "ts": ts,
            "event_id": checkin_event_id,
            "event_type": CHECKIN_EVENT_TYPE,
            "agent_id": pending.agent_id,
            "session_id": assignment.session_ref,
            "payload": checkin_payload,
        }
    )

    if (
        pending.prediction_id is not None
        and pending.prediction_minted_at is not None
        and pending.prediction_due_at is not None
    ):
        forecast_event_id = str(
            uuid.uuid5(
                _EVENT_NAMESPACE,
                f"forecast\x00{assignment.experiment_id}\x00{pending.agent_id}\x00{pending.prediction_id}",
            )
        )
        forecast_payload: dict[str, Any] = {
            "schema": FORECAST_SCHEMA,
            "experiment_id": assignment.experiment_id,
            "variant": assignment.variant,
            "prediction_id": pending.prediction_id,
            "minted_at": pending.prediction_minted_at.isoformat(),
            "due_at": pending.prediction_due_at.isoformat(),
            "ttl_seconds": pending.prediction_ttl_seconds,
            "epistemic_class": pending.epistemic_class,
            "source": "advertised",
        }
        if pending.checkpoint_id is not None:
            forecast_payload["checkpoint_id"] = pending.checkpoint_id
        events.append(
            {
                "ts": pending.prediction_minted_at,
                "event_id": forecast_event_id,
                "event_type": FORECAST_EVENT_TYPE,
                "agent_id": pending.agent_id,
                "session_id": assignment.session_ref,
                "payload": forecast_payload,
            }
        )

    return events


@contextmanager
def checkin_dispatch_observation_scope(invoked_tool: str) -> Iterator[_CheckinDispatchScope]:
    """Scope around ``process_agent_update`` dispatch so ``sync_state`` envelope inspection sees final JSON."""
    scope = _CheckinDispatchScope(invoked_tool=invoked_tool)
    token = _checkin_dispatch_scope.set(scope)
    try:
        yield scope
    finally:
        _checkin_dispatch_scope.reset(token)


def record_workflow_checkin_observation(ctx: Any, serialized_result: Any) -> list[dict[str, Any]]:
    """Record or stage check-in observation at the end of ``run_process_update_workflow``."""
    try:
        pending = build_pending_checkin_observation(ctx)
        if pending is None:
            return []
        scope = _checkin_dispatch_scope.get()
        if scope is not None:
            scope.pending = pending
            return []
        events = prepare_checkin_events(
            pending,
            invoked_tool="process_agent_update",
            final_result=serialized_result,
        )
        if events:
            _schedule_audit_events(events, task_name="checkin_experiment_checkin")
        return events
    except Exception as exc:
        logger.debug("[CHECKIN_EXPERIMENT] workflow check-in observation skipped: %s", exc)
        return []


def flush_scoped_checkin_observation(
    scope: Optional[_CheckinDispatchScope],
    final_result: Any,
) -> list[dict[str, Any]]:
    """Flush a staged check-in observation after ``post_execution_steps`` finish."""
    try:
        if scope is None or scope.pending is None:
            return []
        pending = scope.pending
        scope.pending = None
        events = prepare_checkin_events(
            pending,
            invoked_tool=scope.invoked_tool,
            final_result=final_result,
        )
        if events:
            _schedule_audit_events(events, task_name="checkin_experiment_checkin")
        return events
    except Exception as exc:
        logger.debug("[CHECKIN_EXPERIMENT] scoped check-in flush skipped: %s", exc)
        return []
