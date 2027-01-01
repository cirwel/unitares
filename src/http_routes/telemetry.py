"""Governance telemetry feeds: EISV latest/recent/health, /api/events,
enforcement divergence, lifecycle recency, and the /ws/eisv stream.

Split out of src/http_api.py (see that module for route registration).
"""

from __future__ import annotations

import asyncio
import math
import os
import re
import time
import weakref
from typing import Any

from starlette.responses import JSONResponse


from src.logging_utils import get_logger
from src.broadcaster import broadcaster_instance

from src.http_routes import access
from src.http_routes.findings import (
    PROVENANCE_SOURCE_FINDINGS_TOKEN,
    strip_internal_provenance_fields,
    verify_finding_provenance_mac,
)

logger = get_logger(__name__)

_PROVENANCE_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)
_STRICT_INT_RE = re.compile(r"^[+-]?\d+$")
_MAX_EVENTS_LIMIT = 1000
_MAX_LIFECYCLE_LIMIT = 500


def _invalid_query_param_response(name: str, message: str) -> JSONResponse:
    return JSONResponse(
        {
            "success": False,
            "error": message,
            "parameter": name,
            "events": [],
        },
        status_code=400,
    )


def _parse_int_query_param(
    request,
    name: str,
    *,
    default: int | None,
    min_value: int | None = None,
    max_value: int | None = None,
) -> tuple[int | None, JSONResponse | None]:
    """Parse and range-check an integer query parameter, returning HTTP 400 on failure."""
    raw = request.query_params.get(name)
    if raw is None:
        return default, None
    text = str(raw).strip()
    if not _STRICT_INT_RE.fullmatch(text):
        return None, _invalid_query_param_response(name, f"'{name}' must be an integer")
    try:
        value = int(text)
    except ValueError:
        return None, _invalid_query_param_response(name, f"'{name}' must be an integer")
    if min_value is not None and max_value is not None and (value < min_value or value > max_value):
        return None, _invalid_query_param_response(
            name, f"'{name}' must be between {min_value} and {max_value}"
        )
    if min_value is not None and value < min_value:
        return None, _invalid_query_param_response(name, f"'{name}' must be >= {min_value}")
    if max_value is not None and value > max_value:
        return None, _invalid_query_param_response(name, f"'{name}' must be <= {max_value}")
    return value, None


def _parse_positive_float_query_param(
    request,
    name: str,
    *,
    default: float,
) -> tuple[float | None, JSONResponse | None]:
    """Parse a positive finite float query parameter, returning HTTP 400 on failure."""
    raw = request.query_params.get(name)
    if raw is None:
        return default, None
    text = str(raw).strip()
    if not text or "_" in text:
        return None, _invalid_query_param_response(name, f"'{name}' must be a positive number")
    try:
        value = float(text)
    except ValueError:
        return None, _invalid_query_param_response(name, f"'{name}' must be a positive number")
    if not math.isfinite(value) or value <= 0:
        return None, _invalid_query_param_response(
            name, f"'{name}' must be a positive finite number"
        )
    return value, None


# HTTP polling fallback for EISV (when WebSocket is blocked by proxy auth)
async def http_eisv_latest(request):
    """Return the latest EISV update as JSON (polling fallback for WebSocket)."""
    http_api_token = os.getenv("UNITARES_HTTP_API_TOKEN")
    if not access._check_http_auth(request, http_api_token=http_api_token):
        return access._http_unauthorized()

    if broadcaster_instance.last_update:
        return JSONResponse(broadcaster_instance.last_update)
    return JSONResponse({"type": "no_data", "message": "No EISV updates yet"}, status_code=200)


# Telemetry keys a trajectory view actually consumes. Anything outside this set
# is diagnostic detail that belongs in the full event, not in a 10-second poll.
_COMPACT_TELEMETRY_KEYS = (
    "measurement_source", "behavioral_source", "submitted_source",
    "primary_source", "behavioral_confidence", "missing_inputs",
    "unobserved_share",
    "afferents_recorded", "afferent_source", "afferent_source_field",
    "afferent_count", "afferent_valid_count", "afferent_truncated",
    "afferent_keys", "afferent_policy_applied",
    "enforcement_requested", "enforcement_applied",
)


def _compact_eisv_event(event: dict) -> dict:
    """Project one eisv_update down to the fields a chart reads.

    Deliberately a WHITELIST, not a blacklist of the currently-large keys: a
    new diagnostic field added upstream should not silently re-inflate a
    polled payload. A consumer that needs more asks for the full shape.

    Keys are omitted when absent rather than emitted as null, so a compact
    event stays a strict subset of the full one and the same client code
    parses both.
    """
    out: dict = {}
    for key in ("type", "timestamp", "agent_id", "agent_name", "eisv", "held_axes", "axis_readings", "coherence", "risk"):
        if key in event:
            out[key] = event[key]

    # The verdict, without the ~1.9 KB of reasoning around it. Kept nested so
    # the compact event stays a strict subset of the full one. `sub_action`
    # travels with `action`: a guided check-in is action="proceed",
    # sub_action="guide", and the verdict is sub_action when present.
    decision = event.get("decision")
    if isinstance(decision, dict):
        trimmed = {k: decision[k] for k in ("action", "sub_action") if k in decision}
        if trimmed:
            out["decision"] = trimmed

    telemetry = event.get("eisv_telemetry") or event.get("telemetry")
    if isinstance(telemetry, dict):
        trimmed = {k: telemetry[k] for k in _COMPACT_TELEMETRY_KEYS if k in telemetry}
        if trimmed:
            out["eisv_telemetry"] = trimmed

    # `metrics` is ~1.3 KB of governance detail; the only field read off it
    # here is the source tag the measurement-lane view falls back to.
    metrics = event.get("metrics")
    if isinstance(metrics, dict) and "primary_eisv_source" in metrics:
        out["metrics"] = {"primary_eisv_source": metrics["primary_eisv_source"]}
    return out


async def http_eisv_recent(request):
    """Return the last N eisv_update events in chronological order.

    Backfill endpoint for dashboard clients that just connected — lets the
    chart populate immediately from the broadcaster's ring buffer instead of
    waiting for the next live check-in. Used both by WebSocket clients on
    reconnect and polling-fallback clients (when upstream proxies block the
    WS upgrade, e.g. Cloudflare tunnels without the WebSocket toggle).
    """
    http_api_token = os.getenv("UNITARES_HTTP_API_TOKEN")
    if not access._check_http_auth(request, http_api_token=http_api_token):
        return access._http_unauthorized()

    try:
        limit = int(request.query_params.get("limit", 120))
    except (TypeError, ValueError):
        limit = 120
    limit = max(1, min(limit, 500))

    # Opt-in projection. The default shape is unchanged: WebSocket clients and
    # any other consumer keep the full event. `fields=compact` returns only the
    # keys a trajectory chart reads, which is the difference between a ~6.3 KB
    # and a ~0.5 KB event — measured 343,393 B -> 29,799 B (91.3%) against the
    # live ring buffer. `decision` alone is ~1.9 KB/event and is read by no
    # consumer.
    #
    # CORRECTION (2026-08-28): an earlier version of this comment claimed the
    # dashboard polls this "every ten seconds". It does not — that path is a
    # fallback that runs only while the /ws/eisv socket is down. The saving is
    # per fetch, not per tick.
    compact = str(
        request.query_params.get("fields", "")
    ).strip().lower() == "compact"

    events: list = []
    for event in broadcaster_instance.event_history:
        if isinstance(event, dict) and event.get("type") == "eisv_update":
            events.append(_compact_eisv_event(event) if compact else event)
    events = events[-limit:]
    return JSONResponse({
        "type": "eisv_recent",
        "count": len(events),
        "fields": "compact" if compact else "full",
        "events": events,
    })


async def http_eisv_agents(request):
    """Return the latest check-in of each agent in the EISV ring, newest first.

    The Overview's "who checked in" feed and the Risk picker need one row per
    agent, not the event stream: this folds the broadcaster's in-memory ring
    (up to EVENT_HISTORY_MAX events) server-side, so a browser over a tunnel
    receives a row per agent instead of hundreds of events. Each row is the
    compact projection of that agent's newest event plus how many check-ins
    it has in the ring. ``coverage_start`` is where the ring's memory begins
    (process start, or its oldest retained event once full), because a count
    "in the last hour" is only complete from there.
    """
    http_api_token = os.getenv("UNITARES_HTTP_API_TOKEN")
    if not access._check_http_auth(request, http_api_token=http_api_token):
        return access._http_unauthorized()

    latest: dict[str, dict] = {}
    counts: dict[str, int] = {}
    history = list(broadcaster_instance.event_history)
    for event in history:
        if not (isinstance(event, dict) and event.get("type") == "eisv_update"):
            continue
        agent_id = event.get("agent_id")
        if not agent_id:
            continue
        latest[agent_id] = event
        counts[agent_id] = counts.get(agent_id, 0) + 1

    rows = []
    for agent_id, event in latest.items():
        row = _compact_eisv_event(event)
        row["checkins"] = counts[agent_id]
        rows.append(row)
    rows.sort(key=lambda r: str(r.get("timestamp") or ""), reverse=True)

    coverage_start = broadcaster_instance.started_at
    if history and len(history) == broadcaster_instance.event_history.maxlen:
        oldest = history[0].get("timestamp") if isinstance(history[0], dict) else None
        if isinstance(oldest, str):
            try:
                from datetime import datetime
                coverage_start = max(coverage_start, datetime.fromisoformat(oldest).timestamp())
            except ValueError:
                pass
    return JSONResponse({
        "type": "eisv_agents",
        "count": len(rows),
        "coverage_start": coverage_start,
        "agents": rows,
    })


_EISV_TELEMETRY_HEALTH_CACHE_TTL_SECONDS = 30.0
_eisv_telemetry_health_cache: dict[int, tuple[float, dict[str, Any]]] = {}
_eisv_telemetry_health_locks: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, dict[int, asyncio.Lock]
] = weakref.WeakKeyDictionary()


def _eisv_telemetry_health_lock(days: int) -> asyncio.Lock:
    """Return a per-window single-flight lock scoped to the running event loop."""
    loop = asyncio.get_running_loop()
    per_loop = _eisv_telemetry_health_locks.setdefault(loop, {})
    return per_loop.setdefault(days, asyncio.Lock())


async def http_eisv_telemetry_health(request):
    """GET /v1/eisv/telemetry-health?days=30 — fleet instrumentation health.

    Aggregates the append-only EISV telemetry envelope without feeding any
    result back into measurement, policy, or enforcement.  The outcome slice is
    strict-external and lead-separated; its calibration bins are descriptive,
    clustered audit evidence rather than a claim of predictive lift.

    The redesign refreshes monitor views every ten seconds, while this endpoint
    scans a durable multi-day cohort.  Cache each supported window briefly so a
    dashboard tab does not turn observability into database load.
    """
    http_api_token = os.getenv("UNITARES_HTTP_API_TOKEN")
    if not access._check_http_auth(request, http_api_token=http_api_token):
        return access._http_unauthorized()

    try:
        days = int(request.query_params.get("days", "30"))
    except (TypeError, ValueError):
        days = 30
    days = max(1, min(days, 90))

    now = time.monotonic()
    cached = _eisv_telemetry_health_cache.get(days)
    if cached and now - cached[0] < _EISV_TELEMETRY_HEALTH_CACHE_TTL_SECONDS:
        return JSONResponse(cached[1], headers={"Cache-Control": "private, max-age=30"})

    async with _eisv_telemetry_health_lock(days):
        now = time.monotonic()
        cached = _eisv_telemetry_health_cache.get(days)
        if cached and now - cached[0] < _EISV_TELEMETRY_HEALTH_CACHE_TTL_SECONDS:
            return JSONResponse(cached[1], headers={"Cache-Control": "private, max-age=30"})

        try:
            from src.db import get_db
            from src.eisv_telemetry_health import query_eisv_telemetry_health

            db = get_db()
            async with db.acquire() as conn:
                report = await query_eisv_telemetry_health(conn, window_days=days)
            _eisv_telemetry_health_cache[days] = (time.monotonic(), report)
            return JSONResponse(report, headers={"Cache-Control": "private, max-age=30"})
        except Exception as exc:  # noqa: BLE001 — read-only operator surface
            logger.error("EISV telemetry health query failed: %s", exc)
            return JSONResponse(
                {"success": False, "error": "telemetry health query failed"},
                status_code=500,
            )


_GOVERNANCE_TREND_CACHE_TTL_SECONDS = 600.0
_governance_trend_cache: dict[int, tuple[float, dict[str, Any]]] = {}


async def http_governance_trend(request):
    """GET /v1/governance/trend?days=60 — fleet risk and verdict pressure.

    Fleet-mean risk, guide and pause counts over the seven UTC calendar days
    ending on each day (the latest partial), computed
    from core.agent_state (src/governance_trend.py). Any install can draw it;
    it does not need the Chronicler resident. The query scans the window's
    check-ins and the series move daily, so each window is cached for ten
    minutes.
    """
    http_api_token = os.getenv("UNITARES_HTTP_API_TOKEN")
    if not access._check_http_auth(request, http_api_token=http_api_token):
        return access._http_unauthorized()

    from src.governance_trend import clamp_window, query_governance_trend

    days = clamp_window(request.query_params.get("days", "60"))
    now = time.monotonic()
    cached = _governance_trend_cache.get(days)
    if cached and now - cached[0] < _GOVERNANCE_TREND_CACHE_TTL_SECONDS:
        return JSONResponse(cached[1], headers={"Cache-Control": "private, max-age=600"})

    try:
        from src.db import get_db

        db = get_db()
        async with db.acquire() as conn:
            report = await query_governance_trend(conn, window_days=days)
        _governance_trend_cache[days] = (now, report)
        return JSONResponse(report, headers={"Cache-Control": "private, max-age=600"})
    except Exception as exc:  # noqa: BLE001 — read-only operator surface
        logger.error("Governance trend query failed: %s", exc)
        return JSONResponse(
            {"success": False, "error": "governance trend query failed"},
            status_code=500,
        )


# Events API endpoint for dashboard
async def http_events(request):
    """Return recent governance events for dashboard."""
    http_api_token = os.getenv("UNITARES_HTTP_API_TOKEN")
    if not access._check_http_auth(request, http_api_token=http_api_token):
        return access._http_unauthorized()
    try:
        from src.event_detector import event_detector

        # A mistyped or unsupported filter key used to be dropped silently, so
        # the response came back 200 with the FULL unfiltered set — a caller
        # asking for one event type got everything and no indication the filter
        # had been ignored. Surfaced by the dogfood probe (finding 9028fa1e,
        # 2026-07-28) using `event_type`, which is what the MCP
        # observe(action='audit_events') surface calls the same parameter.
        # `event_type` is now an accepted alias; anything else is a 400 rather
        # than a silent full-table read.
        supported = {"limit", "agent_id", "type", "event_type", "since"}
        unknown = sorted(set(request.query_params.keys()) - supported)
        if unknown:
            return JSONResponse({
                "success": False,
                "error": f"Unsupported filter parameter(s): {', '.join(unknown)}",
                "next_step": "Remove the parameter or use a supported one.",
                "safe_options": sorted(supported),
            }, status_code=400)

        limit, err = _parse_int_query_param(
            request, "limit", default=50, min_value=1, max_value=_MAX_EVENTS_LIMIT
        )
        if err is not None:
            return err
        assert limit is not None
        agent_id = request.query_params.get("agent_id")
        # `type` wins when both are given, so existing callers are unaffected.
        event_type = request.query_params.get("type") or request.query_params.get("event_type")
        since, err = _parse_int_query_param(
            request, "since", default=None, min_value=0
        )
        if err is not None:
            return err

        events = event_detector.get_recent_events(
            limit=limit,
            agent_id=agent_id,
            event_type=event_type,
            since=since
        )

        # Supplement from PostgreSQL when in-memory buffer is thin
        # (e.g. right after a restart)
        if len(events) < limit:
            try:
                from src.audit_db import query_audit_events_async
                from datetime import datetime, timedelta, timezone
                start_time = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
                db_events = await query_audit_events_async(
                    agent_id=agent_id,
                    event_type=event_type,
                    start_time=start_time,
                    limit=limit,
                    order="desc",
                )
                # Merge: use in-memory event_ids to deduplicate
                mem_ids = {e.get("event_id") for e in events if e.get("event_id")}
                # When `since` is given, audit rows with non-int event_ids (UUIDs)
                # are unreachable via the int-cursor protocol and would replay
                # every poll — drop them. See CIRWEL/unitares#25.
                int_cursor = since is not None
                for de in db_events:
                    de_id = de.get("event_id")
                    if de_id in mem_ids:
                        continue
                    if int_cursor:
                        try:
                            int(de_id)
                        except (TypeError, ValueError):
                            continue
                    # Reshape audit row → dashboard event shape
                    payload = de.get("details", {})
                    if not isinstance(payload, dict):
                        payload = {}
                    row = {
                        "type": payload.get("type", de.get("event_type", "")),
                        "severity": payload.get("severity", "info"),
                        "message": payload.get("message", de.get("event_type", "")),
                        "agent_id": de.get("agent_id"),
                        "agent_name": payload.get("agent_name", ""),
                        "timestamp": de.get("timestamp"),
                        "event_id": de_id,
                    }
                    if any(
                        k in payload
                        for k in (
                            "provenance_verified",
                            "verified_actor_agent_uuid",
                            "provenance_source",
                            "provenance_mac",
                        )
                    ):
                        raw_actor = payload.get("verified_actor_agent_uuid")
                        normalized_actor = (
                            raw_actor.lower()
                            if isinstance(raw_actor, str)
                            and _PROVENANCE_UUID_RE.fullmatch(raw_actor.lower())
                            else None
                        )
                        if (
                            payload.get("provenance_source")
                            == PROVENANCE_SOURCE_FINDINGS_TOKEN
                            and payload.get("provenance_verified") is True
                            and normalized_actor is not None
                            and verify_finding_provenance_mac(
                                mac=payload.get("provenance_mac"),
                                provenance_source=PROVENANCE_SOURCE_FINDINGS_TOKEN,
                                verified_actor_agent_uuid=normalized_actor,
                                agent_id=str(row["agent_id"] or ""),
                                event_type=str(row["type"] or ""),
                                severity=str(row["severity"] or ""),
                                agent_name=str(row["agent_name"] or ""),
                                message=str(row["message"] or ""),
                                fingerprint=str(payload.get("fingerprint") or ""),
                                timestamp=de.get("timestamp"),
                            )
                        ):
                            row["provenance_verified"] = True
                            row["verified_actor_agent_uuid"] = normalized_actor
                        else:
                            row["provenance_verified"] = False
                            row["verified_actor_agent_uuid"] = None
                    events.append(row)
                events.sort(key=lambda e: e.get("timestamp", ""), reverse=True)
                events = events[:limit]
            except Exception as db_err:
                logger.debug(f"Audit DB supplement failed (non-fatal): {db_err}")

        return JSONResponse({
            "success": True,
            "events": events,
            "count": len(events)
        })
    except Exception as e:
        logger.error(f"Error fetching events: {e}")
        return JSONResponse({
            "success": False,
            "error": str(e),
            "events": []
        }, status_code=500)


# Event types surfaced by /v1/lifecycle/recent. Pause-side answers
# "why did this agent stop?", resume-side answers "how did it come back?".
_LIFECYCLE_EVENT_TYPES = (
    "lifecycle_paused",
    "lifecycle_resumed",
    "lifecycle_archived",
    "lifecycle_loop_detected",
    "lifecycle_stuck_detected",
    "circuit_breaker_trip",
    "circuit_breaker_reset",
)


async def http_enforcement_divergence(request):
    """GET /v1/enforcement/divergence?days=90 — produced-vs-delivered honesty meter.

    A produced pause VERDICT is not a delivered enforcement ACTION: under the
    deployed advisory posture (ratified 2026-08-06, proprioception contract
    "Deployed posture"), gap-suppression downgrades pauses to proceed at any
    >150s inter-check-in gap. Operator surfaces that read verdict counts as
    enforcement counts are mislabeled against that posture. This endpoint
    reports both meters side by side — produced pauses (auto_attest
    decision='pause'), how many gap-suppressed, delivered pauses
    (lifecycle_paused), and the last delivered timestamp — so the divergence
    is visible by query, not memory. Read-only.
    """
    http_api_token = os.getenv("UNITARES_HTTP_API_TOKEN")
    if not access._check_http_auth(request, http_api_token=http_api_token):
        return access._http_unauthorized()
    try:
        try:
            days = int(request.query_params.get("days", "90"))
        except (TypeError, ValueError):
            days = 90
        days = max(1, min(days, 365))
        from src.db import get_db
        from src.db.mixins.audit import fetch_pause_divergence_summary
        db = get_db()
        async with db.acquire() as conn:
            totals, last_row, weekly = await fetch_pause_divergence_summary(conn, days=days)
        last_delivered = last_row["last_delivered"] if last_row else None
        return JSONResponse({
            "window_days": days,
            "posture": "advisory",
            "produced_pauses": int(totals["produced"]),
            "gap_suppressed": int(totals["gap_suppressed"]),
            "delivered_pauses": int(totals["delivered"]),
            "last_delivered_at": last_delivered.isoformat() if last_delivered else None,
            "weekly": [
                {"week": r["week"], "produced": int(r["produced"]),
                 "delivered": int(r["delivered"])}
                for r in weekly
            ],
            "note": ("A produced pause verdict is not a delivered enforcement "
                     "action; delivered counts may include synthetic test "
                     "fixtures (see the proprioception contract)."),
        })
    except Exception as e:
        logger.error(f"enforcement divergence query failed: {e}")
        return JSONResponse({"error": "query failed"}, status_code=500)


async def http_lifecycle_recent(request):
    """GET /v1/lifecycle/recent — recent lifecycle / circuit-breaker events
    from audit.events with the full payload (reason, EISV, drift) and
    agent label resolution.

    Query params:
      - agent_id: filter to one agent (UUID or label)
      - since: exact ISO-8601 UTC/offset timestamp (overrides hours when given)
      - hours: lookback window in hours (default 24, max 168 when since omitted)
      - limit: max events (default 100, max 500)
    """
    http_api_token = os.getenv("UNITARES_HTTP_API_TOKEN")
    if not access._check_http_auth(request, http_api_token=http_api_token):
        return access._http_unauthorized()
    try:
        from src.audit_db import query_audit_events_async
        from src.lease_plane_telemetry import parse_since_param
        from datetime import datetime, timedelta, timezone

        agent_id_param = request.query_params.get("agent_id")
        limit, err = _parse_int_query_param(
            request, "limit", default=100, min_value=1, max_value=_MAX_LIFECYCLE_LIMIT
        )
        if err is not None:
            return err
        assert limit is not None
        raw_since = request.query_params.get("since")
        if raw_since is not None and raw_since.strip():
            try:
                since_dt = parse_since_param(raw_since)
            except ValueError as exc:
                return JSONResponse(
                    {"success": False, "error": str(exc), "events": []},
                    status_code=400,
                )
            assert since_dt is not None
            start_time = since_dt.isoformat()
            hours_out: int | float = round(
                max(0.0, (datetime.now(timezone.utc) - since_dt).total_seconds() / 3600.0),
                4,
            )
        else:
            raw_hours, err = _parse_positive_float_query_param(
                request, "hours", default=24.0
            )
            if err is not None:
                return err
            assert raw_hours is not None
            hours_clamped = max(1.0 / 3600.0, min(168.0, raw_hours))
            hours_out = int(hours_clamped) if hours_clamped.is_integer() else hours_clamped
            start_time = (
                datetime.now(timezone.utc) - timedelta(hours=hours_clamped)
            ).isoformat()

        # Resolve label → UUID and build a UUID → label lookup for enrichment.
        from src.agent_metadata_model import agent_metadata
        label_to_uuid = {}
        uuid_to_label = {}
        for uuid_, meta in agent_metadata.items():
            label = getattr(meta, "label", None) or ""
            if label:
                label_to_uuid[label] = uuid_
                uuid_to_label[uuid_] = label
        resolved_agent_id = label_to_uuid.get(agent_id_param, agent_id_param) \
            if agent_id_param else None

        rows = await query_audit_events_async(
            agent_id=resolved_agent_id,
            event_types=list(_LIFECYCLE_EVENT_TYPES),
            start_time=start_time,
            limit=limit,
            order="desc",
        )

        events = []
        for r in rows:
            raw_details = r.get("details") or {}
            details = strip_internal_provenance_fields(raw_details)
            events.append({
                "timestamp": r.get("timestamp"),
                "event_type": r.get("event_type"),
                "agent_id": r.get("agent_id"),
                "agent_label": uuid_to_label.get(r.get("agent_id"), ""),
                "reason": details.get("reason") if isinstance(details, dict) else None,
                "details": details,
                "event_id": r.get("event_id"),
            })

        return JSONResponse({
            "success": True,
            "events": events,
            "count": len(events),
            "window_hours": hours_out,
        })
    except Exception as e:
        logger.error(f"Error fetching lifecycle events: {e}")
        return JSONResponse({
            "success": False,
            "error": str(e),
            "events": []
        }, status_code=500)


# ---------------------------------------------------------------------------
# WebSocket endpoint
# ---------------------------------------------------------------------------

async def websocket_eisv_stream(websocket):
    """WebSocket endpoint for live EISV streaming to dashboard."""
    if not access._check_ws_read_auth(websocket, http_api_token=os.getenv("UNITARES_HTTP_API_TOKEN")):
        # Close before accept — uvicorn turns this into a 403 on the handshake,
        # so an unauthorized caller never reaches the broadcaster at all.
        await websocket.close(code=1008)
        return
    await broadcaster_instance.connect(
        websocket, subprotocol=access.ws_accept_subprotocol(websocket)
    )
    try:
        while True:
            # Keep connection alive -- client sends pings, we just listen
            await websocket.receive_text()
    except Exception:
        await broadcaster_instance.disconnect(websocket)
