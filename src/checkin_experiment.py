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
from collections.abc import Iterable, Mapping, Sequence
import concurrent.futures
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]
import hashlib
import json
import os
from pathlib import Path
import re
import threading
import time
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
# Cache sizes keep a typical compacted snapshot around ~5.5–6 MiB (well below
# the 16 MiB _LEDGER_COMPACT_BYTES threshold), while _LEDGER_MIN_GROWTH_FOR_COMPACT
# (8 MiB of new appends) guarantees compaction never re-runs back-to-back.
_ASSIGNMENT_CACHE_MAX = 4_096
_INHERITED_CACHE_MAX = 16_384
_EXPOSURE_DEDUP_MAX = 8_192
_LEDGER_COMPACT_BYTES = 16 * 1024 * 1024
_LEDGER_MIN_GROWTH_FOR_COMPACT = 8 * 1024 * 1024
_DEFAULT_STATE_FILE = (
    Path(__file__).resolve().parent.parent
    / "data"
    / "telemetry"
    / "checkin_experiment_state.jsonl"
)

# Maps (experiment_id, agent_id) -> (csid_ref, transport_ref, updated_ns) most
# recently observed for that agent so calls arriving without an explicit
# client_session_id (e.g. onboard's outer tool_usage wrapper or explicit-UUID
# REST calls) attach to the agent's active session without bleeding across
# distinct X-Session-IDs.
_AGENT_SESSION_REFS: OrderedDict[tuple[str, str], tuple[str, Optional[str], int]] = OrderedDict()
# Cross-token aliases where lookup_token != assignment_key (e.g. csid inheriting
# a pre-onboard transport assignment): (experiment_id, token) -> (ak, ak_kind, updated_ns).
# Kept in a dedicated map and merged with on-disk records by monotonic updated_ns
# under an advisory file lock during compaction so neither LRU eviction of
# self-keyed tokens nor another process's compaction drops or rolls back newer bindings.
_INHERITED_ASSIGNMENTS: OrderedDict[tuple[str, str], tuple[str, str, int]] = OrderedDict()
# Self-keyed bindings (lookup_token == assignment_key), e.g. pre-onboard
# transport sessions awaiting start_session: (experiment_id, token) -> (ak, ak_kind, updated_ns).
_SESSION_ASSIGNMENT_KEYS: OrderedDict[tuple[str, str], tuple[str, str, int]] = OrderedDict()

# Committed exposures confirmed written to PostgreSQL:
# (experiment_id, dedup_session, agent_id) -> set of linked transport_session_refs.
_RECORDED_EXPOSURES: OrderedDict[tuple[str, str, Optional[str]], set[str]] = OrderedDict()
# Uncommitted in-flight exposure reservations awaiting persistence confirmation:
# (experiment_id, dedup_session, agent_id, transport_session_ref).
_INFLIGHT_EXPOSURES: set[tuple[str, str, Optional[str], Optional[str]]] = set()

# _LEDGER_IO_LOCK is acquired only on the background writer thread (and test
# teardown); cold preload runs off the asyncio event loop via
# warm_experiment_ledger_async() (at HTTP/stdio server startup and on cold async
# listing/dispatch entry points) under _LEDGER_LOAD_LOCK over the atomically
# replaced ledger file, with synchronous fallback for direct sync callers.
_LEDGER_IO_LOCK = threading.Lock()
_LEDGER_LOAD_LOCK = threading.Lock()
_LEDGER_NS_LOCK = threading.Lock()
_EXECUTOR_INIT_LOCK = threading.Lock()
_LEDGER_LOADED_PATH: Optional[Path] = None
_LEDGER_APPROX_BYTES: int = 0
_LEDGER_BYTES_SINCE_COMPACT: int = 0
_LAST_LEDGER_NS: int = 0
_LEDGER_EXECUTOR: Optional[concurrent.futures.ThreadPoolExecutor] = None
_PENDING_LEDGER_FUTURES: set[concurrent.futures.Future[Any]] = set()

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
    submitted_tool_results: bool
    tool_results_recorded: bool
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
    """Drain background ledger writes and clear in-process caches between unit tests."""
    global _LEDGER_LOADED_PATH, _LEDGER_APPROX_BYTES, _LEDGER_BYTES_SINCE_COMPACT, _LAST_LEDGER_NS
    pending = list(_PENDING_LEDGER_FUTURES)
    if pending:
        concurrent.futures.wait(pending, timeout=2.0)
        _PENDING_LEDGER_FUTURES.clear()
    with _LEDGER_IO_LOCK, _LEDGER_LOAD_LOCK, _LEDGER_NS_LOCK:
        _AGENT_SESSION_REFS.clear()
        _INHERITED_ASSIGNMENTS.clear()
        _SESSION_ASSIGNMENT_KEYS.clear()
        _RECORDED_EXPOSURES.clear()
        _INFLIGHT_EXPOSURES.clear()
        _UNATTRIBUTED_SURFACE_COUNTS.clear()
        _WARNED_CONFIGS.clear()
        _LEDGER_LOADED_PATH = None
        _LEDGER_APPROX_BYTES = 0
        _LEDGER_BYTES_SINCE_COMPACT = 0
        _LAST_LEDGER_NS = 0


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


def _session_audit_ref(
    raw_session_id: Any,
    *,
    trusted_minted: bool = False,
    signals: Any = None,
) -> Optional[str]:
    """Return the canonical ``audit_reference`` matching ``audit.tool_usage.session_id``."""
    from src.mcp_handlers.context import (
        get_csid_transport_injected,
        get_mcp_session_id,
        get_session_signals,
    )
    from src.mcp_handlers.identity.session import normalize_client_session_id
    from src.mcp_handlers.identity.stable_session import audit_reference

    if not trusted_minted and get_csid_transport_injected():
        return None
    normalized = normalize_client_session_id(raw_session_id)
    if not normalized:
        return None
    if normalized.startswith(("csid:", "xsid:", "mcpsid:")):
        return normalized
    if not trusted_minted:
        active = signals if signals is not None else get_session_signals()
        x_sid = normalize_client_session_id(getattr(active, "x_session_id", None) if active else None)
        x_cid = normalize_client_session_id(getattr(active, "x_client_id", None) if active else None)
        mcp_sid = normalize_client_session_id(
            (getattr(active, "mcp_session_id", None) if active else None) or get_mcp_session_id()
        )
        # Transport headers mirrored into context/arguments by middleware are
        # handled via transport_session_digest() (or ignored for shared X-Client-Id),
        # never recorded as a separate caller session id.
        if (
            (x_sid and normalized == x_sid)
            or (x_cid and normalized == x_cid)
            or (mcp_sid and normalized in {mcp_sid, f"mcp:{mcp_sid}"})
        ):
            return None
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


def _resolve_state_file_path() -> Optional[Path]:
    """Return the durable assignment-ledger path, or ``None`` when disabled."""
    raw = os.getenv("UNITARES_CHECKIN_EXPERIMENT_STATE_FILE")
    if raw is not None:
        cleaned = raw.strip()
        if not cleaned or cleaned.lower() in _DISABLED_VALUES:
            return None
        return Path(cleaned).expanduser()
    if "PYTEST_CURRENT_TEST" in os.environ:
        return None
    return _DEFAULT_STATE_FILE


def _next_ledger_ns() -> int:
    """Return a strictly increasing nanosecond timestamp for ledger overwrite ordering."""
    global _LAST_LEDGER_NS
    now_ns = time.time_ns()
    with _LEDGER_NS_LOCK:
        if now_ns <= _LAST_LEDGER_NS:
            now_ns = _LAST_LEDGER_NS + 1
        _LAST_LEDGER_NS = now_ns
        return now_ns


def _bump_ledger_ns_floor(observed_ns: int) -> None:
    """Advance local timestamp floor to at least ``observed_ns`` when within plausible skew."""
    global _LAST_LEDGER_NS
    if observed_ns <= 0:
        return
    if observed_ns > time.time_ns() + 1_000_000_000:
        return
    with _LEDGER_NS_LOCK:
        if observed_ns > _LAST_LEDGER_NS:
            _LAST_LEDGER_NS = observed_ns


def _record_updated_ns(rec: Mapping[str, Any]) -> int:
    raw = rec.get("u")
    if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0:
        return raw
    return 0


def _ingest_ledger_record_into(
    rec: Mapping[str, Any],
    *,
    inherited: OrderedDict[tuple[str, str], tuple[str, str, int]],
    self_keyed: OrderedDict[tuple[str, str], tuple[str, str, int]],
    agent_refs: OrderedDict[tuple[str, str], tuple[str, Optional[str], int]],
    exposures: OrderedDict[tuple[str, str, Optional[str]], set[str]],
    strict_newer_for_overwritable: bool,
) -> int:
    """Ingest one serialized ledger record into target maps, returning its ``u`` timestamp."""
    kind = rec.get("k")
    exp = rec.get("e")
    if not isinstance(exp, str) or not exp:
        return 0
    rec_u = _record_updated_ns(rec)
    if kind == "assign":
        tok, akey, akind = rec.get("t"), rec.get("ak"), rec.get("ak_kind")
        if isinstance(tok, str) and isinstance(akey, str) and isinstance(akind, str):
            ckey = (exp, tok)
            if tok.startswith("agent:"):
                cur = inherited.get(ckey) or self_keyed.get(ckey)
                allow = cur is None or (
                    rec_u > cur[2] if strict_newer_for_overwritable else rec_u >= cur[2]
                )
                if allow:
                    if tok != akey:
                        _lru_put(inherited, ckey, (akey, akind, rec_u), _INHERITED_CACHE_MAX)
                        self_keyed.pop(ckey, None)
                    else:
                        _lru_put(self_keyed, ckey, (akey, akind, rec_u), _ASSIGNMENT_CACHE_MAX)
                        inherited.pop(ckey, None)
            else:
                if tok != akey:
                    if ckey not in inherited:
                        _lru_put(inherited, ckey, (akey, akind, rec_u), _INHERITED_CACHE_MAX)
                        self_keyed.pop(ckey, None)
                elif ckey not in inherited and ckey not in self_keyed:
                    _lru_put(self_keyed, ckey, (akey, akind, rec_u), _ASSIGNMENT_CACHE_MAX)
    elif kind == "agent_ref":
        aid, csid, tref = rec.get("a"), rec.get("c"), rec.get("tr")
        if isinstance(aid, str) and isinstance(csid, str):
            rkey = (exp, aid)
            cur_ref = agent_refs.get(rkey)
            allow_ref = cur_ref is None or (
                rec_u > cur_ref[2] if strict_newer_for_overwritable else rec_u >= cur_ref[2]
            )
            if allow_ref:
                _lru_put(
                    agent_refs,
                    rkey,
                    (csid, tref if isinstance(tref, str) else None, rec_u),
                    _ASSIGNMENT_CACHE_MAX,
                )
    elif kind == "exposure":
        ds, aid, tref = rec.get("s"), rec.get("a"), rec.get("tr")
        if isinstance(ds, str):
            bkey = (exp, ds, aid if isinstance(aid, str) else None)
            tset = exposures.get(bkey)
            if tset is None:
                tset = set()
                _lru_put(exposures, bkey, tset, _EXPOSURE_DEDUP_MAX)
            else:
                exposures.move_to_end(bkey)
            if isinstance(tref, str) and tref:
                tset.add(tref)
    return rec_u


def _ensure_ledger_loaded() -> Optional[Path]:
    """Load the durable state ledger once per (process, path) without holding ``_LEDGER_IO_LOCK``."""
    global _LEDGER_LOADED_PATH, _LEDGER_APPROX_BYTES, _LEDGER_BYTES_SINCE_COMPACT
    path = _resolve_state_file_path()
    if path is None:
        return None
    if _LEDGER_LOADED_PATH == path:
        return path
    with _LEDGER_LOAD_LOCK:
        if _LEDGER_LOADED_PATH == path:
            return path
        staged_inherited: OrderedDict[tuple[str, str], tuple[str, str, int]] = OrderedDict()
        staged_self_keyed: OrderedDict[tuple[str, str], tuple[str, str, int]] = OrderedDict()
        staged_agent_refs: OrderedDict[tuple[str, str], tuple[str, Optional[str], int]] = OrderedDict()
        staged_exposures: OrderedDict[tuple[str, str, Optional[str]], set[str]] = OrderedDict()
        loaded_bytes = 0
        max_u = 0
        try:
            with path.open("r", encoding="utf-8") as fh:
                for raw_line in fh:
                    loaded_bytes += len(raw_line)
                    if not raw_line.strip():
                        continue
                    try:
                        loaded = json.loads(raw_line)
                    except Exception:
                        continue
                    if isinstance(loaded, Mapping):
                        obs_u = _ingest_ledger_record_into(
                            loaded,
                            inherited=staged_inherited,
                            self_keyed=staged_self_keyed,
                            agent_refs=staged_agent_refs,
                            exposures=staged_exposures,
                            strict_newer_for_overwritable=False,
                        )
                        if obs_u > max_u:
                            max_u = obs_u
        except FileNotFoundError:
            loaded_bytes = 0
        except OSError as exc:
            logger.debug("[CHECKIN_EXPERIMENT] initial state load skipped: %s", exc)
        _bump_ledger_ns_floor(max_u)
        for ckey, val in staged_inherited.items():
            if ckey[1].startswith("agent:"):
                cur = _INHERITED_ASSIGNMENTS.get(ckey) or _SESSION_ASSIGNMENT_KEYS.get(ckey)
                if cur is None or val[2] >= cur[2]:
                    _lru_put(_INHERITED_ASSIGNMENTS, ckey, val, _INHERITED_CACHE_MAX)
                    _SESSION_ASSIGNMENT_KEYS.pop(ckey, None)
            elif ckey not in _INHERITED_ASSIGNMENTS:
                _lru_put(_INHERITED_ASSIGNMENTS, ckey, val, _INHERITED_CACHE_MAX)
                _SESSION_ASSIGNMENT_KEYS.pop(ckey, None)
        for ckey, val in staged_self_keyed.items():
            if ckey[1].startswith("agent:"):
                cur = _INHERITED_ASSIGNMENTS.get(ckey) or _SESSION_ASSIGNMENT_KEYS.get(ckey)
                if cur is None or val[2] >= cur[2]:
                    _lru_put(_SESSION_ASSIGNMENT_KEYS, ckey, val, _ASSIGNMENT_CACHE_MAX)
                    _INHERITED_ASSIGNMENTS.pop(ckey, None)
            elif ckey not in _INHERITED_ASSIGNMENTS and ckey not in _SESSION_ASSIGNMENT_KEYS:
                _lru_put(_SESSION_ASSIGNMENT_KEYS, ckey, val, _ASSIGNMENT_CACHE_MAX)
        for rkey, rval in staged_agent_refs.items():
            cur_ref = _AGENT_SESSION_REFS.get(rkey)
            if cur_ref is None or rval[2] >= cur_ref[2]:
                _lru_put(_AGENT_SESSION_REFS, rkey, rval, _ASSIGNMENT_CACHE_MAX)
        for bkey, tset in staged_exposures.items():
            existing_set = _RECORDED_EXPOSURES.get(bkey)
            if existing_set is None:
                _lru_put(_RECORDED_EXPOSURES, bkey, set(tset), _EXPOSURE_DEDUP_MAX)
            else:
                _RECORDED_EXPOSURES.move_to_end(bkey)
                existing_set.update(tset)
        _LEDGER_APPROX_BYTES = loaded_bytes
        _LEDGER_BYTES_SINCE_COMPACT = 0
        _LEDGER_LOADED_PATH = path
    return path


async def warm_experiment_ledger_async() -> None:
    """Preload the active experiment's durable ledger off the asyncio event loop."""
    path = _resolve_state_file_path()
    if path is None or _LEDGER_LOADED_PATH == path:
        return
    cfg = resolve_experiment_config()
    if not cfg.enabled or not cfg.variants:
        return
    await asyncio.to_thread(_ensure_ledger_loaded)


def _merge_records_for_compaction(
    disk_path: Path, local_snapshot: Sequence[Mapping[str, Any]]
) -> list[dict[str, Any]]:
    """Merge on-disk records from other processes with ``local_snapshot`` without rolling back newer writes."""
    inherited: OrderedDict[tuple[str, str], tuple[str, str, int]] = OrderedDict()
    self_keyed: OrderedDict[tuple[str, str], tuple[str, str, int]] = OrderedDict()
    agent_refs: OrderedDict[tuple[str, str], tuple[str, Optional[str], int]] = OrderedDict()
    exposures: OrderedDict[tuple[str, str, Optional[str]], set[str]] = OrderedDict()

    try:
        with disk_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    parsed = json.loads(line)
                except Exception:
                    continue
                if isinstance(parsed, Mapping):
                    _ingest_ledger_record_into(
                        parsed,
                        inherited=inherited,
                        self_keyed=self_keyed,
                        agent_refs=agent_refs,
                        exposures=exposures,
                        strict_newer_for_overwritable=False,
                    )
    except OSError:
        pass
    for item in local_snapshot:
        _ingest_ledger_record_into(
            item,
            inherited=inherited,
            self_keyed=self_keyed,
            agent_refs=agent_refs,
            exposures=exposures,
            strict_newer_for_overwritable=True,
        )

    merged: list[dict[str, Any]] = []
    for (exp, tok), (akey, akind, u_ns) in inherited.items():
        merged.append({"k": "assign", "e": exp, "t": tok, "ak": akey, "ak_kind": akind, "u": u_ns})
    for (exp, tok), (akey, akind, u_ns) in self_keyed.items():
        merged.append({"k": "assign", "e": exp, "t": tok, "ak": akey, "ak_kind": akind, "u": u_ns})
    for (exp, aid), (csid, tref, u_ns) in agent_refs.items():
        merged.append({"k": "agent_ref", "e": exp, "a": aid, "c": csid, "tr": tref, "u": u_ns})
    for (exp, ds, aid), transports in exposures.items():
        if not transports:
            merged.append({"k": "exposure", "e": exp, "s": ds, "a": aid, "tr": None})
        else:
            for tref in sorted(transports):
                merged.append({"k": "exposure", "e": exp, "s": ds, "a": aid, "tr": tref})
    return merged


def _snapshot_for_compaction() -> list[dict[str, Any]]:
    """Capture a consistent snapshot for atomic compaction, preserving per-record timestamps."""
    rows: list[dict[str, Any]] = []
    for (exp, tok), (akey, akind, u_ns) in list(_INHERITED_ASSIGNMENTS.items()):
        rows.append({"k": "assign", "e": exp, "t": tok, "ak": akey, "ak_kind": akind, "u": u_ns})
    for (exp, tok), (akey, akind, u_ns) in list(_SESSION_ASSIGNMENT_KEYS.items()):
        rows.append({"k": "assign", "e": exp, "t": tok, "ak": akey, "ak_kind": akind, "u": u_ns})
    for (exp, aid), (csid, tref, u_ns) in list(_AGENT_SESSION_REFS.items()):
        rows.append({"k": "agent_ref", "e": exp, "a": aid, "c": csid, "tr": tref, "u": u_ns})
    for (exp, ds, aid), transports in list(_RECORDED_EXPOSURES.items()):
        snap_transports = sorted(transports)
        if not snap_transports:
            rows.append({"k": "exposure", "e": exp, "s": ds, "a": aid, "tr": None})
        else:
            for tref in snap_transports:
                rows.append({"k": "exposure", "e": exp, "s": ds, "a": aid, "tr": tref})
    return rows


def _write_ledger_records_sync(
    path: Path,
    payload: str,
    compact_snapshot: Optional[list[dict[str, Any]]] = None,
) -> None:
    """Append serialized records (and cross-process-safe compact) in the worker thread."""
    global _LEDGER_APPROX_BYTES
    with _LEDGER_IO_LOCK:
        lock_fh = None
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            if fcntl is not None:
                lock_path = path.with_suffix(f"{path.suffix}.lock")
                lock_fh = lock_path.open("a+", encoding="utf-8")
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            with path.open("a", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
            st = path.stat()
            _LEDGER_APPROX_BYTES = st.st_size
            if st.st_size > _LEDGER_COMPACT_BYTES and compact_snapshot is not None:
                merged_items = _merge_records_for_compaction(path, compact_snapshot)
                tmp = path.with_suffix(f"{path.suffix}.tmp.{os.getpid()}")
                try:
                    compacted = "".join(
                        json.dumps(item, separators=(",", ":")) + "\n"
                        for item in merged_items
                    )
                    with tmp.open("w", encoding="utf-8") as cfh:
                        cfh.write(compacted)
                    os.replace(tmp, path)
                    _LEDGER_APPROX_BYTES = len(compacted.encode("utf-8"))
                except OSError:
                    try:
                        tmp.unlink(missing_ok=True)
                    except OSError:
                        pass
        except OSError as exc:
            logger.debug("[CHECKIN_EXPERIMENT] state write skipped: %s", exc)
        finally:
            if lock_fh is not None:
                try:
                    if fcntl is not None:
                        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                except OSError:
                    pass
                try:
                    lock_fh.close()
                except OSError:
                    pass


def _persist_ledger_records(path: Optional[Path], records: Sequence[Mapping[str, Any]]) -> None:
    """Submit state-ledger appends to a single-worker background executor without holding file-I/O locks."""
    global _LEDGER_EXECUTOR, _LEDGER_APPROX_BYTES, _LEDGER_BYTES_SINCE_COMPACT
    if path is None or not records:
        return
    payload = "".join(json.dumps(dict(r), separators=(",", ":")) + "\n" for r in records)
    added_len = len(payload)
    _LEDGER_APPROX_BYTES += added_len
    _LEDGER_BYTES_SINCE_COMPACT += added_len
    min_growth = max(1, _LEDGER_MIN_GROWTH_FOR_COMPACT)
    if (
        _LEDGER_APPROX_BYTES > _LEDGER_COMPACT_BYTES
        and _LEDGER_BYTES_SINCE_COMPACT >= min_growth
    ):
        _LEDGER_BYTES_SINCE_COMPACT = 0
        compact_snap: Optional[list[dict[str, Any]]] = _snapshot_for_compaction()
    else:
        compact_snap = None

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        _write_ledger_records_sync(path, payload, compact_snap)
        return

    executor = _LEDGER_EXECUTOR
    if executor is None:
        with _EXECUTOR_INIT_LOCK:
            if _LEDGER_EXECUTOR is None:
                _LEDGER_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
                    max_workers=1, thread_name_prefix="checkin-exp-ledger"
                )
            executor = _LEDGER_EXECUTOR
    fut = executor.submit(_write_ledger_records_sync, path, payload, compact_snap)
    _PENDING_LEDGER_FUTURES.add(fut)
    fut.add_done_callback(_PENDING_LEDGER_FUTURES.discard)


def _store_assignment_binding(
    experiment_id: str,
    token: str,
    resolved: tuple[str, str],
    *,
    updated_ns: int,
) -> None:
    akey, akind = resolved
    ckey = (experiment_id, token)
    entry = (akey, akind, updated_ns)
    if token != akey:
        _lru_put(_INHERITED_ASSIGNMENTS, ckey, entry, _INHERITED_CACHE_MAX)
        _SESSION_ASSIGNMENT_KEYS.pop(ckey, None)
    else:
        _lru_put(_SESSION_ASSIGNMENT_KEYS, ckey, entry, _ASSIGNMENT_CACHE_MAX)
        if token.startswith("agent:"):
            _INHERITED_ASSIGNMENTS.pop(ckey, None)


def _get_assignment_binding(
    experiment_id: str, token: str, *, touch: bool = True
) -> Optional[tuple[str, str]]:
    ckey = (experiment_id, token)
    inherited = _INHERITED_ASSIGNMENTS.get(ckey)
    if inherited is not None:
        if touch:
            _INHERITED_ASSIGNMENTS.move_to_end(ckey)
        return (inherited[0], inherited[1])
    self_keyed = _SESSION_ASSIGNMENT_KEYS.get(ckey)
    if self_keyed is not None:
        if touch:
            _SESSION_ASSIGNMENT_KEYS.move_to_end(ckey)
        return (self_keyed[0], self_keyed[1])
    return None


def _lookup_cached_assignment(
    experiment_id: str, lookup_tokens: Sequence[str]
) -> Optional[tuple[str, str]]:
    for token in lookup_tokens:
        cached = _get_assignment_binding(experiment_id, token, touch=True)
        if cached is not None:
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

    ledger_path = _ensure_ledger_loaded()
    ledger_writes: list[dict[str, Any]] = []

    valid_agent = _canonical_uuid(agent_id)
    transport_ref = (
        pre_resolved_transport_ref
        if pre_resolved_transport_ref is not None
        else transport_session_digest(signals)
    )
    if pre_resolved_session_ref is not None:
        csid_ref = pre_resolved_session_ref
    elif minted_session_id is not None:
        csid_ref = _session_audit_ref(minted_session_id, trusted_minted=True, signals=signals)
    else:
        csid_ref = _session_audit_ref(session_id, trusted_minted=False, signals=signals)

    prior_saved_entry = (
        _AGENT_SESSION_REFS.get((cfg.experiment_id, valid_agent))
        if valid_agent
        else None
    )
    prior_saved_ref = (
        (prior_saved_entry[0], prior_saved_entry[1])
        if prior_saved_entry is not None
        else None
    )
    if valid_agent and csid_ref:
        ref_key = (cfg.experiment_id, valid_agent)
        new_ref = (csid_ref, transport_ref)
        if prior_saved_ref != new_ref:
            ref_u = _next_ledger_ns()
            _lru_put(
                _AGENT_SESSION_REFS,
                ref_key,
                (csid_ref, transport_ref, ref_u),
                _ASSIGNMENT_CACHE_MAX,
            )
            ledger_writes.append(
                {
                    "k": "agent_ref",
                    "e": cfg.experiment_id,
                    "a": valid_agent,
                    "c": csid_ref,
                    "tr": transport_ref,
                    "u": ref_u,
                }
            )
    elif valid_agent and not csid_ref:
        if prior_saved_ref is not None:
            saved_csid, saved_transport = prior_saved_ref
            if transport_ref is None or transport_ref == saved_transport:
                csid_ref = saved_csid

    csid_token = _assignment_key_for_session_ref("csid", csid_ref) if csid_ref else None
    transport_token = f"transport:{transport_ref}" if transport_ref else None
    agent_token = f"agent:{valid_agent}" if valid_agent else None

    lookup_tokens: list[str] = []
    if csid_token:
        lookup_tokens.append(csid_token)
    if transport_token:
        lookup_tokens.append(transport_token)
    # Include agent_token when csid_token is absent OR when valid_agent had no
    # prior csid session ref yet (so a session first seen via agent-only call
    # keeps its arm when its client_session_id first appears, without bleeding
    # across distinct resumed csid sessions).
    if agent_token and (not csid_token or prior_saved_ref is None):
        lookup_tokens.append(agent_token)

    if not lookup_tokens and not agent_token:
        return None

    resolved = _lookup_cached_assignment(cfg.experiment_id, lookup_tokens)
    if resolved is None:
        if csid_token:
            resolved = (csid_token, "caller_session")
        elif agent_token:
            resolved = (agent_token, "agent_uuid")
        else:
            assert transport_token is not None
            resolved = (transport_token, "transport_session")

    assignment_key, assignment_key_kind = resolved

    for tok, overwrite in (
        (csid_token, False),
        (transport_token, False),
        (agent_token, True),
    ):
        if not tok:
            continue
        existing = _get_assignment_binding(cfg.experiment_id, tok, touch=True)
        if existing is None or (overwrite and existing != resolved):
            assign_u = _next_ledger_ns()
            _store_assignment_binding(
                cfg.experiment_id, tok, resolved, updated_ns=assign_u
            )
            ledger_writes.append(
                {
                    "k": "assign",
                    "e": cfg.experiment_id,
                    "t": tok,
                    "ak": assignment_key,
                    "ak_kind": assignment_key_kind,
                    "u": assign_u,
                }
            )

    _persist_ledger_records(ledger_path, ledger_writes)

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


def _exposure_reservation_from_row(
    row: Mapping[str, Any]
) -> Optional[tuple[str, str, Optional[str], Optional[str]]]:
    if row.get("event_type") != EXPOSURE_EVENT_TYPE:
        return None
    payload = row.get("payload")
    if not isinstance(payload, Mapping):
        return None
    exp = payload.get("experiment_id")
    if not isinstance(exp, str) or not exp:
        return None
    dedup_session = row.get("session_id") or payload.get("assignment_key")
    if not isinstance(dedup_session, str) or not dedup_session:
        return None
    aid = row.get("agent_id")
    aid_str = aid if isinstance(aid, str) and aid else None
    tref = payload.get("transport_session_ref")
    tref_str = tref if isinstance(tref, str) and tref else None
    return (exp, dedup_session, aid_str, tref_str)


def _commit_persisted_exposure(
    reservation: tuple[str, str, Optional[str], Optional[str]]
) -> None:
    exp, dedup_session, aid, tref = reservation
    _INFLIGHT_EXPOSURES.discard(reservation)
    base_key = (exp, dedup_session, aid)
    transports = _RECORDED_EXPOSURES.get(base_key)
    if transports is None:
        transports = set()
        _lru_put(_RECORDED_EXPOSURES, base_key, transports, _EXPOSURE_DEDUP_MAX)
    else:
        _RECORDED_EXPOSURES.move_to_end(base_key)
    if tref:
        transports.add(tref)
    _persist_ledger_records(
        _resolve_state_file_path(),
        [{"k": "exposure", "e": exp, "s": dedup_session, "a": aid, "tr": tref}],
    )


def _release_uncommitted_inflight(events: Sequence[Mapping[str, Any]]) -> None:
    for row in events:
        res = _exposure_reservation_from_row(row)
        if res is not None:
            _INFLIGHT_EXPOSURES.discard(res)


async def persist_experiment_audit_events(events: list[dict[str, Any]]) -> bool:
    """Persist prepared ``audit.events`` rows via ``db.append_audit_event`` (fail-open).

    Exposure deduplication commits to ``_RECORDED_EXPOSURES`` and the durable
    ledger ONLY after ``db.append_audit_event`` returns ``True``; failed,
    uninitialized, or cancelled writes release their in-flight reservation so
    subsequent calls retry emitting the session's exposure.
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
            if ok:
                wrote_any = True
                res = _exposure_reservation_from_row(row)
                if res is not None:
                    _commit_persisted_exposure(res)
        return wrote_any
    except Exception as exc:
        logger.debug("[CHECKIN_EXPERIMENT] audit write skipped: %s", exc)
        return False
    finally:
        _release_uncommitted_inflight(events)


def _schedule_audit_events(events: list[dict[str, Any]], *, task_name: str) -> None:
    if not events:
        return
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        _release_uncommitted_inflight(events)
        return
    try:
        from src.background_tasks import create_tracked_task

        task = create_tracked_task(persist_experiment_audit_events(events), name=task_name)
        if hasattr(task, "add_done_callback") and callable(task.add_done_callback):
            task.add_done_callback(lambda _t: _release_uncommitted_inflight(events))
    except Exception as exc:
        _release_uncommitted_inflight(events)
        logger.debug("[CHECKIN_EXPERIMENT] could not schedule %s: %s", task_name, exc)


def _is_exposure_already_covered(
    experiment_id: str,
    dedup_session: str,
    agent_id: Optional[str],
    transport_ref: Optional[str],
) -> bool:
    base_key = (experiment_id, dedup_session, agent_id)
    committed = _RECORDED_EXPOSURES.get(base_key)
    if committed is not None:
        _RECORDED_EXPOSURES.move_to_end(base_key)
        if transport_ref is None or transport_ref in committed:
            return True
    # Also suppress concurrent bursts in the same turn while a matching write is in flight.
    if (experiment_id, dedup_session, agent_id, transport_ref) in _INFLIGHT_EXPOSURES:
        return True
    if transport_ref is None and any(
        exp == experiment_id and ds == dedup_session and aid == agent_id
        for (exp, ds, aid, _tr) in _INFLIGHT_EXPOSURES
    ):
        return True
    return False


def prepare_exposure_event(
    assignment: SessionVariantAssignment,
    *,
    exposure_surface: str,
    now: Optional[datetime] = None,
    deduplicate: bool = True,
) -> Optional[dict[str, Any]]:
    """Build one ``checkin_experiment.exposure.v1`` event, reserving dedup until DB commit."""
    if deduplicate:
        _ensure_ledger_loaded()
    dedup_session = assignment.session_ref or assignment.assignment_key
    tref = assignment.transport_session_ref
    if deduplicate and _is_exposure_already_covered(
        assignment.experiment_id, dedup_session, assignment.agent_id, tref
    ):
        return None

    base_key = (assignment.experiment_id, dedup_session, assignment.agent_id)
    is_transport_link_update = bool(
        deduplicate and tref is not None and base_key in _RECORDED_EXPOSURES
    )
    if deduplicate:
        _INFLIGHT_EXPOSURES.add((assignment.experiment_id, dedup_session, assignment.agent_id, tref))

    ts = now or datetime.now(timezone.utc)
    id_material = (
        f"exposure_link\x00{assignment.experiment_id}\x00{dedup_session}\x00{assignment.agent_id or ''}\x00{tref}"
        if is_transport_link_update
        else f"exposure\x00{assignment.experiment_id}\x00{dedup_session}\x00{assignment.agent_id or ''}"
    )
    event_id = str(uuid.uuid5(_EVENT_NAMESPACE, id_material))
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
        from src.mcp_handlers.context import get_context_resolved_agent_id

        # Discovery requests (MCP tools/list, GET /v1/tools) carry no tool
        # arguments; get_context_client_session_id() holds transport middleware's
        # raw X-Session-ID or X-Client-Id, so pass session_id=None and rely on
        # transport_session_digest(signals) + resolved agent context only.
        assignment = resolve_session_assignment(
            agent_id=get_context_resolved_agent_id(),
            session_id=None,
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
    latency_ms: Optional[int] = None,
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
        # Backdate exposure to the start of tool execution so outcomes/tool rows
        # written inside the handler (e.g. first-call record_result) never precede
        # the session's first_exposed_at timestamp.
        elapsed_ms = max(0, int(latency_ms)) if isinstance(latency_ms, (int, float)) else 0
        call_start = datetime.now(timezone.utc) - timedelta(milliseconds=elapsed_ms + 5)
        event = prepare_exposure_event(assignment, exposure_surface=surface, now=call_start)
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
                "consult(" in next_action,
                next_action.lower().startswith("paused"),
                raw_policy.get("action") not in (None, "proceed"),
                bool(raw_loop.get("advisory")),
            )
        )
        return surfaced, served_mode

    # Canonical process_agent_update payload (compact/mirror, minimal, standard, full).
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
    mirror_lines = reply_payload.get("mirror")
    mirror_surfaced = bool(
        isinstance(mirror_lines, list)
        and any(
            "request_review" in str(line)
            or "consult(" in str(line)
            or "Loop pattern" in str(line)
            for line in mirror_lines
        )
    )
    top_action = reply_payload.get("action")
    top_sub_action = reply_payload.get("sub_action")
    surfaced = any(
        (
            decision.get("action") not in (None, "proceed", "continue"),
            top_action not in (None, "proceed", "continue"),
            decision.get("sub_action") not in (None, "approve"),
            top_sub_action not in (None, "approve"),
            policy.get("action") not in (None, "proceed", "continue"),
            bool(reply_payload.get("guidance")),
            bool(reply_payload.get("review_suggested")),
            bool(loop_det.get("advisory")),
            mirror_surfaced,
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
    submitted_tool_results = bool(isinstance(recent_tools, list) and len(recent_tools) > 0)

    result_dict = getattr(ctx, "result", None) or {}
    evidence_status = str(result_dict.get("evidence_status") or "")
    tool_results_recorded = bool(
        submitted_tool_results and evidence_status in {"recorded", "recorded:shadow"}
    )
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
        submitted_tool_results=submitted_tool_results,
        tool_results_recorded=tool_results_recorded,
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
    exposure_ts = (
        min(ts, pending.prediction_minted_at)
        if pending.prediction_minted_at is not None
        else ts
    )
    events: list[dict[str, Any]] = []

    exposure_ev = prepare_exposure_event(
        assignment,
        exposure_surface=f"checkin:{invoked_tool[:48]}",
        now=exposure_ts,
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
        "submitted_tool_results": pending.submitted_tool_results,
        "tool_results_recorded": pending.tool_results_recorded,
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
        raw_gov = (
            reply_payload.get("raw_governance")
            if isinstance(reply_payload, Mapping)
            else None
        )
        reply_exposes_prediction = bool(
            isinstance(reply_payload, Mapping)
            and (
                reply_payload.get("prediction_id") == pending.prediction_id
                or (
                    isinstance(raw_gov, Mapping)
                    and raw_gov.get("prediction_id") == pending.prediction_id
                )
            )
        )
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
            "source": "advertised" if reply_exposes_prediction else "unadvertised",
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
