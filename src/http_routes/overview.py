"""Registry and overview feeds for dashboards: agent history, tier
distribution, knowledge flow, automations, activity, incidents,
violation taxonomy, and silent-bootstrap observability.

Split out of src/http_api.py (see that module for route registration).
"""

from __future__ import annotations

import json
import os
import re

from starlette.responses import JSONResponse


from src.logging_utils import get_logger
from src.broadcaster import broadcaster_instance

from src.http_routes import access
from src.http_routes.findings import strip_internal_provenance_fields

logger = get_logger(__name__)

_STRICT_INT_RE = re.compile(r"^[+-]?\d+$")


def _parse_int_query_param(
    request,
    name: str,
    *,
    default: int,
    empty_key: str,
) -> tuple[int | None, JSONResponse | None]:
    """Parse an integer query parameter strictly, returning HTTP 400 on malformed input."""
    raw = request.query_params.get(name)
    if raw is None:
        return default, None
    text = str(raw).strip()
    if not _STRICT_INT_RE.fullmatch(text):
        return None, JSONResponse(
            {
                "success": False,
                "error": f"'{name}' must be an integer",
                "parameter": name,
                empty_key: [],
            },
            status_code=400,
        )
    try:
        return int(text), None
    except ValueError:
        return None, JSONResponse(
            {
                "success": False,
                "error": f"'{name}' must be an integer",
                "parameter": name,
                empty_key: [],
            },
            status_code=400,
        )


async def http_agent_history(request):
    """GET /v1/agents/{agent_id}/history — an agent's EISV state trajectory.

    Reads core.agent_state (append-only measured observations, indexed by
    identity_id/recorded_at). E lives in state_json, the rest are columns.
    Returns oldest→newest points so the chart reads left-to-right. Synthetic
    bootstrap rows are excluded, and agent-authored reports stay explicitly
    separated from automatic substrate interpretations. Trajectory statistics
    cover the requested observations before chart decimation. Full telemetry
    envelopes are opt-in: true includes every point, latest only the final one.
    """
    http_api_token = os.getenv("UNITARES_HTTP_API_TOKEN")
    if not access._check_http_auth(request, http_api_token=http_api_token):
        return access._http_unauthorized()
    agent_id = request.path_params.get("agent_id", "")
    try:
        limit = int(request.query_params.get("limit", "80"))
    except (TypeError, ValueError):
        limit = 80
    limit = max(2, min(limit, 400))
    # Context-aware: 'recent' = the last `limit` raw check-ins (event-by-event);
    # 'all' = ~`limit` real check-ins sampled evenly across the agent's whole
    # lifespan (decimation, not averaging — every point is a real check-in).
    mode = "all" if request.query_params.get("mode") == "all" else "recent"
    telemetry_option = str(
        request.query_params.get("include_telemetry", "")
    ).strip().lower()
    include_telemetry = telemetry_option in ("1", "true", "yes", "latest")
    telemetry_mode = (
        "latest" if telemetry_option == "latest"
        else "all" if include_telemetry else "none"
    )
    try:
        from src.db import get_db
        from src.db.mixins.identity import resolve_identity_ids_for_agent_handle
        from src.db.mixins.state import fetch_agent_history_rows

        db = get_db()
        async with db.acquire() as conn:
            # Identity resolution: check-in history is keyed by the agent's UUID
            # identity, but the agent list may show the structured id (mcp_DATE_<8hex>)
            # whose suffix is that UUID's prefix. Match exact id OR the UUID identity
            # whose prefix == the structured id's trailing 8 hex. The numbered CTE
            # carries the total so the panel can tell how much history exists.
            identity_ids = await resolve_identity_ids_for_agent_handle(conn, agent_id)
            raw_rows = (
                await fetch_agent_history_rows(
                    conn, identity_ids=identity_ids, limit=limit, mode=mode
                )
                if identity_ids
                else []
            )
        rows = [_normalize_history_row(r) for r in raw_rows]
        total = rows[0]["total"] if rows else 0
        agent_report_total = rows[0]["agent_report_total"] if rows else 0
        substrate_total = rows[0]["substrate_total"] if rows else 0
        telemetry_total = rows[0]["telemetry_total"] if rows else 0
        from src.eisv_telemetry import summarize_state_eisv_telemetry
        stated_traces = _reconstruct_stated_confidence_series(rows)
        points = []
        prev_returned_row: dict | None = None
        for index, r in enumerate(rows):
            state_json = r["state_json"]
            telemetry_summary = summarize_state_eisv_telemetry(state_json)
            axis_readings = _compact_axis_readings(state_json)
            raw_inst = state_json.get("eisv_instrument")
            inst_id = r.get("instrument_id") if "instrument_id" in r else (
                raw_inst.get("id") if isinstance(raw_inst, dict) else None
            )
            eff_inst_id = (
                r.get("effective_instrument_id")
                if "effective_instrument_id" in r
                else inst_id
            )
            point = {
                "t": r["recorded_at"].isoformat(),
                "E": r["e"], "I": r["i"], "S": r["s_entropy"], "V": r["v"],
                "coherence": r["coherence"], "risk": r["risk_score"],
                # The governance action and EISV verdict tier paired with this
                # row's risk. Both are persisted into state_json by
                # record_agent_state, so no extra column or join is needed.
                # `action` is the decision vocabulary ('approve' | 'guide' |
                # 'cirs_block' | 'risk_pause' | 'reject'); `verdict` is the risk
                # tier ('safe' | 'caution' | 'high-risk'). Rows written before
                # the action-write landed carry neither, so both may be null —
                # consumers must not read a missing action as 'approve'.
                #
                # A hard action recorded here is a verdict the policy PRODUCED.
                # It is not evidence that an intervention was delivered:
                # gap-suppression downgrades pauses to proceed at any >150s
                # inter-check-in gap. See /v1/enforcement/divergence.
                "action": state_json.get("action"),
                "verdict": state_json.get("verdict"),
                "epistemic_class": r["epistemic_class"],
                "telemetry_available": bool(r["telemetry_available"]),
                "telemetry": telemetry_summary,
                "instrument_id": inst_id,
                "effective_instrument_id": eff_inst_id,
                "axis_readings": axis_readings,
                "stated_confidence": stated_traces[index],
                # Response-local source runs over unsampled history. Consumers
                # must not join equal-source points across different runs.
                "chart_segments": {
                    "eisv": r.get("eisv_segment"),
                    "coherence": r.get("coherence_segment"),
                },
            }
            obs_prev_point, interval_inflection = _resolve_inflection_predecessor(
                prev_returned_point=points[-1] if points else None,
                prev_returned_row=prev_returned_row,
                curr_row=r,
                curr_point=point,
                mode=mode,
                total=total,
                returned_count=len(rows),
            )
            point["inflection"] = _point_inflection(obs_prev_point, point)
            if interval_inflection is not None:
                point["sampled_interval_inflection"] = interval_inflection
            prev_returned_row = r
            envelope_requested = telemetry_mode == "all" or (
                telemetry_mode == "latest" and index == len(rows) - 1
            )
            if envelope_requested and isinstance(state_json.get("eisv_telemetry"), dict):
                point["telemetry_envelope"] = state_json["eisv_telemetry"]
            points.append(point)
        trajectory_stats = rows[0].get("trajectory_stats") if rows else None
        if isinstance(trajectory_stats, str):
            trajectory_stats = json.loads(trajectory_stats)
        trajectory_context = _history_trajectory_context(
            trajectory_stats, agent_id=agent_id, mode=mode,
            limit=limit, points_returned=len(points), total=total,
        )
        return JSONResponse({
            "success": True,
            "agent_id": agent_id,
            "mode": mode,
            "count": len(points),
            "total": total,
            "observation_summary": {
                "state_rows": total,
                "agent_reports": agent_report_total,
                "substrate_rows": substrate_total,
                "other_rows": max(0, total - agent_report_total - substrate_total),
                "telemetry_envelopes": telemetry_total,
            },
            "telemetry_included": include_telemetry,
            "telemetry_mode": telemetry_mode,
            "trajectory_context": trajectory_context,
            "points": points,
        })
    except Exception as exc:  # noqa: BLE001 — read-only panel endpoint, degrade gracefully
        return JSONResponse({"success": False, "error": str(exc)}, status_code=500)


def _compact_axis_readings(state_json: dict) -> dict | None:
    """Compact per-point axis_readings projection without repeating prose notes."""
    from src.reading_coverage import axis_readings_for_stored_state

    _, readings = axis_readings_for_stored_state(state_json)
    if not isinstance(readings, dict):
        return None
    return {
        "shown_from": readings.get("shown_from"),
        "axes": readings.get("axes"),
    }


def _parse_iso_datetime(value):
    """Parse an ISO-8601 timestamp or pass through a datetime in UTC."""
    from datetime import datetime, timezone

    if isinstance(value, datetime):
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


def _decode_json_object(value) -> dict:
    """Decode a JSONB column value arriving as a dict or unparsed JSON text."""
    if isinstance(value, dict):
        return value
    if isinstance(value, (str, bytes)):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {}
        except (TypeError, ValueError):
            return {}
    return {}


def _normalize_history_row(row) -> dict:
    """Convert an asyncpg.Record or dict row into a plain dict with decoded state_json."""
    d = row if isinstance(row, dict) else dict(row)
    raw_state = d.get("state_json")
    if not isinstance(raw_state, dict):
        d = dict(d)
        d["state_json"] = _decode_json_object(raw_state)
    return d


def _decode_unsampled_prev(row) -> tuple[bool, dict | None]:
    """Extract the pre-window/pre-decimation SQL predecessor projection when present."""
    if row is None:
        return False, None
    d = row if isinstance(row, dict) else dict(row)
    if "unsampled_prev" not in d:
        return False, None
    raw = d.get("unsampled_prev")
    if isinstance(raw, (str, bytes)):
        try:
            raw = json.loads(raw)
        except (TypeError, ValueError):
            raw = None
    return True, raw if isinstance(raw, dict) else None


def _reconstruct_stated_confidence_series(rows: list) -> list[dict | None]:
    """Reconstruct sparse per-row stated_confidence traces without interpolating gaps."""
    from src.stated_confidence import (
        DEFAULTED_SOURCES,
        build_trace,
        clean_history,
        compact_trace,
    )

    def _strip_note(trace: dict | None) -> dict | None:
        compact = compact_trace(trace)
        if isinstance(compact, dict):
            compact.pop("note", None)
        return compact

    traces: list[dict | None] = []
    seq_prev_tail: tuple | None = None
    seq_prev_recorded_at = None

    for index, raw_row in enumerate(rows):
        r = _normalize_history_row(raw_row)
        state_json = r["state_json"]
        block = state_json.get("stated_confidence")
        history = clean_history(block.get("history") if isinstance(block, dict) else None)
        envelope = state_json.get("eisv_telemetry")
        envelope = envelope if isinstance(envelope, dict) else None
        self_report = (
            envelope.get("self_report")
            if envelope is not None and isinstance(envelope.get("self_report"), dict)
            else None
        )
        curr_recorded_at = _parse_iso_datetime(r.get("recorded_at"))
        curr_tail_key = (
            (history[-1].get("at"), history[-1].get("value")) if history else None
        )

        # 1. Explicit per-check-in classification recorded at check-in time.
        stmt_src = (
            self_report.get("confidence_statement_source")
            if self_report is not None
            else None
        )
        if not isinstance(stmt_src, str) and self_report is not None:
            raw_conf_src = self_report.get("confidence_source")
            if isinstance(raw_conf_src, str) and raw_conf_src in DEFAULTED_SOURCES:
                stmt_src = "defaulted"

        if stmt_src in ("stated", "capped"):
            if history:
                raw_trace = build_trace(history[:-1], history[-1])
            else:
                # snapshot_for_persistence() omits state_json.stated_confidence
                # while DB restoration is pending; reconstruct this check-in's
                # statement from self_report without claiming statement #1.
                from src.stated_confidence import classify_statement

                reported = self_report.get("confidence_reported") if self_report else None
                effective = self_report.get("confidence_effective") if self_report else None
                rec = classify_statement(
                    reported,
                    effective,
                    capped=(stmt_src == "capped"),
                    confidence_source=None,
                    at=(envelope.get("observed_at") if envelope else None)
                    or (curr_recorded_at.isoformat() if curr_recorded_at else ""),
                )
                raw_trace = build_trace([], rec)
                if isinstance(raw_trace, dict):
                    raw_trace["statements"] = None
            traces.append(_strip_note(raw_trace))
            seq_prev_tail = curr_tail_key
            seq_prev_recorded_at = curr_recorded_at
            continue
        if stmt_src == "defaulted":
            traces.append(_strip_note(build_trace(history, {"source": "defaulted"})))
            seq_prev_tail = curr_tail_key
            seq_prev_recorded_at = curr_recorded_at
            continue
        if stmt_src == "not_stated":
            traces.append(_strip_note(build_trace(history, None)) if history else None)
            seq_prev_tail = curr_tail_key
            seq_prev_recorded_at = curr_recorded_at
            continue

        # 2. Legacy rows without explicit confidence_statement_source.
        if not history:
            traces.append(None)
            seq_prev_tail = None
            seq_prev_recorded_at = curr_recorded_at
            continue

        tail = history[-1]
        tail_at = _parse_iso_datetime(tail.get("at"))
        has_sql_lineage, sql_prev = _decode_unsampled_prev(r)

        if has_sql_lineage:
            has_prev_row = sql_prev is not None
            prev_tail_list = (
                clean_history([sql_prev.get("stated_tail")])
                if sql_prev is not None and sql_prev.get("stated_tail") is not None
                else []
            )
            prev_tail_key = (
                (prev_tail_list[0].get("at"), prev_tail_list[0].get("value"))
                if prev_tail_list
                else None
            )
            prev_recorded_at = (
                _parse_iso_datetime(sql_prev.get("recorded_at"))
                if sql_prev is not None
                else None
            )
        else:
            has_prev_row = index > 0
            prev_tail_key = seq_prev_tail
            prev_recorded_at = seq_prev_recorded_at

        value_matches = True
        if self_report is not None and "confidence_reported" in self_report:
            reported = self_report.get("confidence_reported")
            value_matches = (
                isinstance(reported, (int, float))
                and not isinstance(reported, bool)
                and abs(float(reported) - float(tail["value"])) < 1e-6
            )

        stated_here = False
        if value_matches:
            not_after_persist = (
                tail_at is None
                or curr_recorded_at is None
                or (tail_at - curr_recorded_at).total_seconds() <= 2.0
            )
            if has_prev_row:
                if curr_tail_key != prev_tail_key and not_after_persist:
                    if prev_tail_key is not None:
                        stated_here = True
                    elif (
                        tail_at is None
                        or prev_recorded_at is None
                        or tail_at > prev_recorded_at
                    ):
                        stated_here = True
            elif has_sql_lineage:
                # rn == 1 in core.agent_state: no prior non-synthetic row exists,
                # so a single stored statement not dated after persistence was
                # stated on this check-in regardless of DB persistence duration.
                stated_here = len(history) == 1 and not_after_persist
            else:
                # In-memory mock slice without SQL lineage: if total > len(rows)
                # or tail_at precedes recorded_at on a sliced first row, verify
                # Phase-3 tail.at matches Phase-4 observed_at (when observed_at
                # is causally valid) or matches recorded_at within 2s when sliced.
                row_total = r.get("total")
                is_window_slice = isinstance(row_total, int) and row_total > len(rows)
                observed_at = (
                    _parse_iso_datetime(envelope.get("observed_at"))
                    if envelope is not None
                    else None
                )
                causal_observed_at = (
                    observed_at is not None
                    and (
                        curr_recorded_at is None
                        or (observed_at - curr_recorded_at).total_seconds() <= 2.0
                    )
                )
                if causal_observed_at and tail_at is not None:
                    stated_here = (
                        abs((observed_at - tail_at).total_seconds()) <= 2.0
                        and not_after_persist
                    )
                elif curr_recorded_at is not None and tail_at is not None:
                    stated_here = (
                        -2.0 <= (curr_recorded_at - tail_at).total_seconds() <= 2.0
                    )
                else:
                    stated_here = len(history) == 1

        seq_prev_tail = curr_tail_key
        seq_prev_recorded_at = curr_recorded_at
        raw_trace = (
            build_trace(history[:-1], tail)
            if stated_here
            else build_trace(history, None)
        )
        traces.append(_strip_note(raw_trace))
    return traces


def _recorded_source_name(value) -> bool:
    return isinstance(value, str) and bool(value) and value not in ("unknown", "unknown_legacy")


def _recorded_instrument_id(value) -> bool:
    return isinstance(value, str) and bool(value)


def _has_recorded_source(point: dict | None) -> bool:
    """True only when ``point`` carries a recorded telemetry envelope source, not a legacy inference."""
    if not isinstance(point, dict):
        return False
    if point.get("telemetry_available") is False:
        return False
    tel = point.get("telemetry")
    if isinstance(tel, dict) and tel.get("schema") == "eisv.telemetry.summary.legacy":
        return False
    return True


def _unsampled_prev_point_projection(
    sql_prev: dict,
    *,
    curr_row: dict,
    curr_point: dict,
) -> dict:
    """Build a lightweight point projection for an observation's unsampled predecessor."""
    from src.eisv_telemetry import active_terms_summary, summarize_state_eisv_telemetry

    if sql_prev.get("telemetry_available"):
        prev_primary = sql_prev.get("primary_source") or "unknown"
        prev_meas = sql_prev.get("measurement_source") or prev_primary
        prev_terms = active_terms_summary({
            "kind": sql_prev.get("derivation_kind"),
            "components": {"dimensions": sql_prev.get("derivation_dimensions")},
        })
    else:
        legacy_summary = summarize_state_eisv_telemetry({
            "behavioral_eisv": sql_prev.get("behavioral_eisv"),
            "sensor_eisv_source": sql_prev.get("sensor_eisv_source"),
        })
        prev_primary = legacy_summary.get("primary_source")
        prev_meas = legacy_summary.get("measurement_source")
        prev_terms = None

    curr_tel = curr_point.get("telemetry") or {}
    curr_seg = (curr_point.get("chart_segments") or {}).get("eisv")
    same_sql_segment = (
        sql_prev.get("primary_source") == (curr_tel.get("primary_source") if curr_point.get("telemetry_available") else "unknown")
        and sql_prev.get("measurement_source") == (curr_tel.get("measurement_source") if curr_point.get("telemetry_available") else "unknown")
        and sql_prev.get("instrument_id") == curr_row.get("instrument_id")
    )
    prev_seg = (
        curr_seg
        if curr_seg is None or same_sql_segment
        else curr_seg - 1
    )
    from datetime import timezone

    prev_at = _parse_iso_datetime(sql_prev.get("recorded_at"))
    return {
        "t": (
            prev_at.astimezone(timezone.utc).isoformat()
            if prev_at is not None
            else sql_prev.get("recorded_at")
        ),
        "telemetry_available": bool(sql_prev.get("telemetry_available")),
        "instrument_id": sql_prev.get("instrument_id"),
        "effective_instrument_id": (
            sql_prev.get("effective_instrument_id")
            if "effective_instrument_id" in sql_prev
            else sql_prev.get("instrument_id")
        ),
        "telemetry": {
            "primary_source": prev_primary,
            "measurement_source": prev_meas,
            "active_terms": prev_terms,
        },
        "chart_segments": {"eisv": prev_seg},
    }


def _transition_inflection_between(
    prev_point: dict | None,
    curr_point: dict | None,
) -> tuple[list[str], dict]:
    """Compare two points for source_switch, instrument_change, or composition_shift."""
    if prev_point is None or curr_point is None:
        return [], {}
    curr_tel = curr_point.get("telemetry") or {}
    prev_tel = prev_point.get("telemetry") or {}
    curr_primary = curr_tel.get("primary_source")
    curr_meas = curr_tel.get("measurement_source")
    prev_primary = prev_tel.get("primary_source")
    prev_meas = prev_tel.get("measurement_source")
    prev_recorded = _has_recorded_source(prev_point)
    curr_recorded = _has_recorded_source(curr_point)
    causes: list[str] = []
    detail: dict = {}

    if (
        prev_recorded
        and curr_recorded
        and _recorded_source_name(prev_primary)
        and _recorded_source_name(curr_primary)
        and (
            prev_primary != curr_primary
            or (
                _recorded_source_name(prev_meas)
                and _recorded_source_name(curr_meas)
                and prev_meas != curr_meas
            )
        )
    ):
        causes.append("source_switch")
        detail["source_change"] = {
            "from": f"{prev_primary}/{prev_meas}",
            "to": f"{curr_primary}/{curr_meas}",
        }

    prev_inst = (
        prev_point.get("effective_instrument_id")
        if "effective_instrument_id" in prev_point
        else prev_point.get("instrument_id")
    )
    curr_raw_inst = curr_point.get("instrument_id")
    curr_eff_inst = (
        curr_point.get("effective_instrument_id")
        if "effective_instrument_id" in curr_point
        else curr_raw_inst
    )
    # Only emit instrument_change on a row that actually carries a new recorded
    # stamp (never on an unstamped row itself, and never on initial NULL -> v1).
    if (
        _recorded_instrument_id(prev_inst)
        and _recorded_instrument_id(curr_raw_inst)
        and _recorded_instrument_id(curr_eff_inst)
        and prev_inst != curr_eff_inst
    ):
        causes.append("instrument_change")
        inst_change: dict = {
            "from": prev_inst,
            "to": curr_eff_inst,
        }
        if not _recorded_instrument_id(prev_point.get("instrument_id")):
            inst_change["across_unrecorded"] = True
        detail["instrument_change"] = inst_change

    curr_terms = curr_tel.get("active_terms")
    prev_terms = prev_tel.get("active_terms")
    if (
        prev_recorded
        and curr_recorded
        and curr_primary == "behavioral"
        and prev_primary == "behavioral"
        and curr_meas == prev_meas
        and isinstance(curr_terms, dict)
        and isinstance(prev_terms, dict)
        and curr_terms != prev_terms
    ):
        added: dict[str, list[str]] = {}
        dropped: dict[str, list[str]] = {}
        for axis in ("E", "I", "S"):
            c_set = set(curr_terms.get(axis) or ())
            p_set = set(prev_terms.get(axis) or ())
            add_list = [t for t in (curr_terms.get(axis) or ()) if t not in p_set]
            drop_list = [t for t in (prev_terms.get(axis) or ()) if t not in c_set]
            if add_list:
                added[axis] = add_list
            if drop_list:
                dropped[axis] = drop_list
        if added or dropped:
            causes.append("composition_shift")
            if added:
                detail["added_terms"] = added
            if dropped:
                detail["dropped_terms"] = dropped

    return causes, detail


def _resolve_inflection_predecessor(
    *,
    prev_returned_point: dict | None,
    prev_returned_row: dict | None,
    curr_row: dict,
    curr_point: dict,
    mode: str,
    total: int,
    returned_count: int,
) -> tuple[dict | None, dict | None]:
    """Return (immediate_unsampled_predecessor, sampled_interval_inflection).

    Observation-level inflection compares ``curr_point`` strictly against its
    immediate unsampled predecessor (``rn - 1``). When decimation skips one or
    more observations between ``prev_returned_point`` and ``curr_point``,
    net endpoint differences and pre-decimation SQL run-counter excursions
    (source, instrument, and behavioral term composition) across the skipped
    observations ``(prev_returned_rn, curr_rn - 1]`` are surfaced separately on
    ``sampled_interval_inflection`` rather than stamped with ``curr_point``'s
    timestamp.
    """
    curr_d = _normalize_history_row(curr_row)
    prev_ret_d = _normalize_history_row(prev_returned_row) if prev_returned_row is not None else None
    has_sql_lineage, sql_prev = _decode_unsampled_prev(curr_d)
    curr_rn = curr_d.get("rn")
    prev_returned_rn = prev_ret_d.get("rn") if prev_ret_d is not None else None

    if has_sql_lineage:
        obs_prev = (
            _unsampled_prev_point_projection(
                sql_prev, curr_row=curr_d, curr_point=curr_point
            )
            if sql_prev is not None
            else None
        )
        skipped = (
            curr_rn - prev_returned_rn - 1
            if isinstance(curr_rn, int) and isinstance(prev_returned_rn, int)
            else 0
        )
        if (
            prev_returned_point is not None
            and prev_ret_d is not None
            and obs_prev is not None
            and sql_prev is not None
            and skipped > 0
        ):
            gap_causes, gap_detail = _transition_inflection_between(
                prev_returned_point, obs_prev
            )
            both_sources_recorded = (
                _has_recorded_source(prev_returned_point)
                and _has_recorded_source(obs_prev)
            )
            prev_tel = prev_returned_point.get("telemetry") or {}
            obs_prev_tel = obs_prev.get("telemetry") or {}
            prev_src_run = prev_ret_d.get("source_run")
            obs_prev_src_run = curr_d.get("prev_obs_source_run")
            if (
                "source_switch" not in gap_causes
                and isinstance(prev_src_run, int)
                and isinstance(obs_prev_src_run, int)
                and obs_prev_src_run > prev_src_run
            ):
                same_recorded_source = (
                    both_sources_recorded
                    and prev_tel.get("primary_source") == obs_prev_tel.get("primary_source")
                    and prev_tel.get("measurement_source") == obs_prev_tel.get("measurement_source")
                )
                gap_causes.append(
                    "source_excursion"
                    if same_recorded_source
                    else "unplotted_source_transition"
                )
                gap_detail["source_transitions"] = obs_prev_src_run - prev_src_run

            # Check effective instrument difference across skipped gap even if
            # obs_prev itself was unstamped (e.g. skipped v2 followed by skipped NULL).
            prev_eff_inst = (
                prev_returned_point.get("effective_instrument_id")
                if "effective_instrument_id" in prev_returned_point
                else prev_returned_point.get("instrument_id")
            )
            obs_prev_eff_inst = (
                obs_prev.get("effective_instrument_id")
                if "effective_instrument_id" in obs_prev
                else obs_prev.get("instrument_id")
            )
            if (
                "instrument_change" not in gap_causes
                and _recorded_instrument_id(prev_eff_inst)
                and _recorded_instrument_id(obs_prev_eff_inst)
                and prev_eff_inst != obs_prev_eff_inst
            ):
                gap_causes.append("instrument_change")
                gap_detail["instrument_change"] = {
                    "from": prev_eff_inst,
                    "to": obs_prev_eff_inst,
                }

            prev_inst_run = prev_ret_d.get("instrument_run")
            obs_prev_inst_run = curr_d.get("prev_obs_instrument_run")
            if (
                "instrument_change" not in gap_causes
                and isinstance(prev_inst_run, int)
                and isinstance(obs_prev_inst_run, int)
                and obs_prev_inst_run > prev_inst_run
            ):
                same_recorded_inst = (
                    _recorded_instrument_id(prev_eff_inst)
                    and _recorded_instrument_id(obs_prev_eff_inst)
                    and prev_eff_inst == obs_prev_eff_inst
                )
                gap_causes.append(
                    "instrument_excursion"
                    if same_recorded_inst
                    else "unplotted_instrument_transition"
                )
                gap_detail["instrument_transitions"] = obs_prev_inst_run - prev_inst_run

            prev_comp_run = prev_ret_d.get("composition_run")
            obs_prev_comp_run = curr_d.get("prev_obs_composition_run")
            if (
                "composition_shift" not in gap_causes
                and isinstance(prev_comp_run, int)
                and isinstance(obs_prev_comp_run, int)
                and obs_prev_comp_run > prev_comp_run
            ):
                prev_terms = prev_tel.get("active_terms")
                obs_prev_terms = obs_prev_tel.get("active_terms")
                same_behavioral_terms = (
                    both_sources_recorded
                    and prev_tel.get("primary_source") == "behavioral"
                    and obs_prev_tel.get("primary_source") == "behavioral"
                    and prev_tel.get("measurement_source") == obs_prev_tel.get("measurement_source")
                    and isinstance(prev_terms, dict)
                    and isinstance(obs_prev_terms, dict)
                    and prev_terms == obs_prev_terms
                )
                gap_causes.append(
                    "composition_excursion"
                    if same_behavioral_terms
                    else "unplotted_composition_transition"
                )
                gap_detail["composition_transitions"] = obs_prev_comp_run - prev_comp_run

            if gap_causes:
                return obs_prev, {
                    "after_t": prev_returned_point.get("t"),
                    "through_t": obs_prev.get("t"),
                    "skipped_observations": skipped,
                    "causes": gap_causes,
                    **gap_detail,
                }
        return obs_prev, None

    # Mock rows without SQL unsampled_prev projection: check whether rows are decimated.
    skipped_mock = (
        curr_rn - prev_returned_rn - 1
        if isinstance(curr_rn, int) and isinstance(prev_returned_rn, int)
        else (
            max(1, (total - returned_count) // max(1, returned_count - 1))
            if mode == "all" and prev_returned_point is not None and total > returned_count
            else 0
        )
    )
    if prev_returned_point is not None and skipped_mock > 0:
        gap_causes, gap_detail = _transition_inflection_between(
            prev_returned_point, curr_point
        )
        interval = (
            {
                "after_t": prev_returned_point.get("t"),
                "through_t": curr_point.get("t"),
                "skipped_observations": skipped_mock,
                "causes": gap_causes,
                **gap_detail,
            }
            if gap_causes
            else None
        )
        return None, interval

    return prev_returned_point, None


def _point_inflection(prev_point: dict | None, curr_point: dict) -> dict:
    """Classify the mechanism behind a history point's movement or stability."""
    curr_tel = curr_point.get("telemetry") or {}
    curr_primary = curr_tel.get("primary_source")
    causes, detail = _transition_inflection_between(prev_point, curr_point)

    readings = curr_point.get("axis_readings")
    axes = readings.get("axes") if isinstance(readings, dict) else None
    shown_from = readings.get("shown_from") if isinstance(readings, dict) else (
        curr_primary if _has_recorded_source(curr_point) else None
    )
    if shown_from == "ode_fallback":
        causes.append("ode_prior")
    elif shown_from == "behavioral" and isinstance(axes, dict):
        read_axes = [
            ax for ax in ("E", "I", "S")
            if isinstance(axes.get(ax), dict) and axes[ax].get("status") == "read"
        ]
        held_axes = [
            ax for ax in ("E", "I", "S", "V")
            if isinstance(axes.get(ax), dict) and axes[ax].get("status") == "held"
        ]
        unscored_axes = [
            ax for ax in ("E", "I", "S", "V")
            if isinstance(axes.get(ax), dict)
            and axes[ax].get("status") in ("never_read", "stale")
        ]
        if read_axes:
            causes.append("new_observation")
            detail["read_axes"] = read_axes
        elif held_axes:
            causes.append("held_carry")
        if held_axes:
            detail["held_axes"] = held_axes
        if unscored_axes:
            detail["unscored_axes"] = unscored_axes

    return {"causes": causes, **detail}


def _history_trajectory_context(stats, *, agent_id, mode, limit, points_returned, total):
    """Describe the SQL observation scope without inferring policy or outcomes."""
    stats = dict(stats) if isinstance(stats, dict) else {}
    observations = stats.get("observations", 0 if total == 0 else None)
    transitions = stats.get("transitions") or {
        "primary_source": 0 if total == 0 else None,
        "measurement_source": 0 if total == 0 else None,
        "maturity_phase": 0 if total == 0 else None,
        "unknown_source_observations": 0 if total == 0 else None,
        "unknown_maturity_observations": 0 if total == 0 else None,
    }
    return {
        "schema": "eisv.trajectory-context.v1",
        "subject": {"kind": "agent", "agent_id": agent_id},
        "source": "core.agent_state",
        "policy_applied": False,
        "requested_window": {
            "mode": mode,
            "limit": limit,
            "basis": "all_observations" if mode == "all" else "latest_observations",
        },
        "observations": observations,
        "points_returned": points_returned,
        "total_observations": total,
        "sampling": "event_index_decimation" if mode == "all" else "none",
        "status": "no_observations" if total == 0 else (
            "available" if stats else "unavailable"
        ),
        "first_observed_at": stats.get("first_observed_at"),
        "last_observed_at": stats.get("last_observed_at"),
        "elapsed_seconds": stats.get("elapsed_seconds"),
        "cadence": stats.get("cadence") or {
            "gap_count": 0 if total == 0 else None,
            "zero_gap_count": 0 if total == 0 else None,
            "median_seconds": None, "p95_seconds": None, "max_seconds": None,
        },
        "transitions": transitions,
        "slopes_per_hour": stats.get("slopes_per_hour") or dict.fromkeys("EISV"),
        "slope_observations": stats.get("slope_observations") or {
            key: 0 if total == 0 else None for key in "EISV"
        },
        "slope_method": "ordinary_least_squares_on_recorded_at",
        "limitations": [
            "Slopes describe recorded measurements per wall-clock hour, not outcomes.",
            "Source or maturity transitions can change the measurement regime; "
            "the regression does not correct for these changes.",
            "Unknown provenance remains unknown and transitions include changes "
            "to or from unknown; synthetic bootstrap rows are excluded.",
        ],
    }


async def http_tier_distribution(request):
    """GET /v1/agents/tier_distribution — full-fleet trust-tier counts.

    trust_tier is computed per agent (resolve_trust_tier), but the last-computed
    value is cached in core.identities.metadata->'trust_tier'. One GROUP BY gives
    the true distribution across all identities cheaply, without recomputing
    per agent. Identities with no cached tier (never earned one) fold to unknown.
    """
    http_api_token = os.getenv("UNITARES_HTTP_API_TOKEN")
    if not access._check_http_auth(request, http_api_token=http_api_token):
        return access._http_unauthorized()
    try:
        from src.db import get_db
        from src.db.mixins.identity import fetch_identity_tier_counts

        db = get_db()
        async with db.acquire() as conn:
            rows = await fetch_identity_tier_counts(conn)
        order = ["verified", "established", "emerging", "provisional", "unknown"]
        tiers = {t: 0 for t in order}
        for r in rows:
            t = r["tier"] if r["tier"] in tiers else "unknown"
            tiers[t] += int(r["n"])
        total = sum(tiers.values())
        return JSONResponse({
            "success": True,
            "tiers": tiers,
            "total": total,
            "earned": total - tiers["unknown"],
        })
    except Exception as exc:  # noqa: BLE001 — read-only panel endpoint, degrade gracefully
        return JSONResponse({"success": False, "error": str(exc)}, status_code=500)


async def http_knowledge_flow(request):
    """GET /v1/knowledge/flow?limit=25 — cross-agent knowledge flow.

    Top (builder, source) agent pairs: the builder authored a discovery that
    links as related to one the source authored (src/knowledge_flow.py).
    Reads canonical PostgreSQL edges and related_to arrays; a database
    connection outage maps to HTTP 503 (GraphProbeError), and other query
    failures return HTTP 500. ``limit`` is clamped to 1..100.
    """
    http_api_token = os.getenv("UNITARES_HTTP_API_TOKEN")
    if not access._check_http_auth(request, http_api_token=http_api_token):
        return access._http_unauthorized()
    from src.knowledge_flow import GraphProbeError, clamp_limit, query_knowledge_flow

    limit = clamp_limit(request.query_params.get("limit"))
    try:
        from src.db import get_db

        return JSONResponse(await query_knowledge_flow(get_db(), limit=limit))
    except GraphProbeError as exc:
        logger.error("Knowledge flow graph probe failed: %s", exc)
        return JSONResponse(
            {"success": False, "error": "knowledge graph unavailable"},
            status_code=503,
        )
    except Exception as exc:  # noqa: BLE001 — read-only panel endpoint, degrade gracefully
        logger.error("Knowledge flow query failed: %s", exc)
        return JSONResponse(
            {"success": False, "error": "knowledge flow query failed"},
            status_code=500,
        )


async def http_bootstrap_silent(request):
    """GET /v1/bootstrap/silent — agents bootstrapped past N hours with no real check-in.

    Validation surface for onboard-bootstrap-checkin §6 (population
    observability). The proposal exists to count exactly this population:
    agents with a synthetic t=0 anchor but no measured trajectory.

    Query params:
      min_age_hours (int, default 24): skip recently-bootstrapped agents
                                       that may genuinely be about to check in.
      limit (int, default 50, max 200): cap the returned list.

    Returns:
      {success, count, min_age_hours, agents: [{agent_id, identity_id,
        bootstrap_state_id, bootstrap_recorded_at, bootstrap_age_hours,
        display_name}]}
    """
    http_api_token = os.getenv("UNITARES_HTTP_API_TOKEN")
    if not access._check_http_auth(request, http_api_token=http_api_token):
        return access._http_unauthorized()

    try:
        min_age_hours = int(request.query_params.get("min_age_hours", 24))
    except (TypeError, ValueError):
        min_age_hours = 24
    min_age_hours = max(0, min_age_hours)

    try:
        limit = int(request.query_params.get("limit", 50))
    except (TypeError, ValueError):
        limit = 50
    limit = max(1, min(limit, 200))

    try:
        from src.db import get_db
        db = get_db()
        count = await db.count_bootstrap_only_agents(min_age_hours=min_age_hours)
        rows = await db.list_bootstrap_only_agents(
            min_age_hours=min_age_hours, limit=limit,
        )
    except Exception as e:
        return JSONResponse(
            {"success": False, "error": f"bootstrap_silent query failed: {e}"},
            status_code=500,
        )

    # Datetimes need to be JSON-serializable.
    def _norm(row):
        out = dict(row)
        ts = out.get("bootstrap_recorded_at")
        if ts is not None and hasattr(ts, "isoformat"):
            out["bootstrap_recorded_at"] = ts.isoformat()
        age = out.get("bootstrap_age_hours")
        if age is not None:
            out["bootstrap_age_hours"] = round(float(age), 3)
        return out

    return JSONResponse({
        "success": True,
        "count": count,
        "min_age_hours": min_age_hours,
        "limit": limit,
        "returned": len(rows),
        "agents": [_norm(r) for r in rows],
    })


# How each incident type reaches the audit trail. An empty or old list reads as
# a quiet fleet unless the reader knows how the rows are produced. Neither
# producer records its runs here, so absence is stated as undetermined, never
# as "nothing was looking" or "nothing was found".
# anomaly_detected is written only when a caller runs detect_anomalies
# (observe(action='anomalies')); nothing schedules it. Until 2026-09-26 the
# dashboard's Anomalies card called it on every refresh, so the feed looked
# continuous; #2494 removed that card and with it the only regular producer.
# Deliberately not a list of causes. An empty or old feed is consistent with a
# producer that did not run, one that ran and found nothing new, one that
# errored, and a finding whose audit write to PostgreSQL failed (the JSONL
# record survives it; this endpoint reads PostgreSQL). Naming some of these
# would imply the rest were ruled out.
_ABSENCE_UNDETERMINED = (
    "undetermined: this feed holds findings that reached the audit database, "
    "not a record of runs, so an empty or old feed does not show that nothing "
    "was found"
)
INCIDENT_PRODUCERS = {
    "anomaly_detected": {
        "cadence": "on_demand",
        "written_by": "detect_anomalies",
        "absence_means": _ABSENCE_UNDETERMINED,
    },
    "stuck_detected": {
        "cadence": "scheduled",
        "written_by": "detect_stuck_agents (5-minute background sweep)",
        "absence_means": _ABSENCE_UNDETERMINED,
    },
}


# Incident history endpoint (anomalies + stuck agents from audit log)
async def http_incidents(request):
    """Return historical anomaly and stuck-agent incidents from the audit trail."""
    http_api_token = os.getenv("UNITARES_HTTP_API_TOKEN")
    if not access._check_http_auth(request, http_api_token=http_api_token):
        return access._http_unauthorized()
    try:
        from src.audit_db import query_audit_events_async

        event_type = request.query_params.get("type")  # "anomaly_detected" or "stuck_detected"
        # At least 1: newest_at is read off the first row, so an empty page
        # would report a type with rows as having none.
        raw_limit, err = _parse_int_query_param(
            request, "limit", default=200, empty_key="incidents"
        )
        if err is not None:
            return err
        assert raw_limit is not None
        limit = max(1, min(raw_limit, 500))

        # Query both types if none specified
        types_to_query = [event_type] if event_type else ["anomaly_detected", "stuck_detected"]
        all_events = []
        producers = {}
        for et in types_to_query:
            events = await query_audit_events_async(event_type=et, order="desc", limit=limit)
            for ev in events:
                if isinstance(ev, dict) and isinstance(ev.get("details"), dict) and "provenance_mac" in ev["details"]:
                    all_events.append({**ev, "details": strip_internal_provenance_fields(ev["details"])})
                else:
                    all_events.append(ev)
            if et in INCIDENT_PRODUCERS:
                producers[et] = {
                    **INCIDENT_PRODUCERS[et],
                    "newest_at": events[0].get("timestamp") if events else None,
                }

        # Sort by timestamp descending, limit total
        all_events.sort(key=lambda e: e.get("timestamp", ""), reverse=True)
        all_events = all_events[:limit]

        return JSONResponse({
            "success": True,
            "incidents": all_events,
            "count": len(all_events),
            "producers": producers,
        })
    except Exception as e:
        logger.error(f"Error fetching incidents: {e}")
        return JSONResponse({"success": False, "error": str(e), "incidents": []}, status_code=500)


# Activity sparkline endpoint
async def http_activity(request):
    """Return check-in activity buckets for sparkline chart."""
    http_api_token = os.getenv("UNITARES_HTTP_API_TOKEN")
    if not access._check_http_auth(request, http_api_token=http_api_token):
        return access._http_unauthorized()

    try:
        raw_window, err = _parse_int_query_param(
            request, "window", default=60, empty_key="buckets"
        )
        if err is not None:
            return err
        raw_bucket, err = _parse_int_query_param(
            request, "bucket", default=5, empty_key="buckets"
        )
        if err is not None:
            return err
        assert raw_window is not None and raw_bucket is not None
        # Clamp to reasonable limits
        window = max(10, min(raw_window, 360))
        bucket = max(1, min(raw_bucket, 30))
        buckets = broadcaster_instance.get_activity_buckets(
            window_minutes=window, bucket_minutes=bucket
        )
        return JSONResponse({
            "success": True,
            "buckets": buckets,
            "window_minutes": window,
            "bucket_minutes": bucket,
            # In-memory history: after a restart, or once the ring is full,
            # the window is only partly covered. Epoch seconds.
            "coverage_start": broadcaster_instance.activity_coverage_start(window),
            # Exact counts over the whole window; the aligned buckets can start
            # up to one bucket late, so a total must not sum them.
            "totals": broadcaster_instance.activity_totals(window),
        })
    except Exception as e:
        logger.error(f"Error fetching activity: {e}")
        return JSONResponse({
            "success": False,
            "error": str(e),
            "buckets": []
        }, status_code=500)


# ---------------------------------------------------------------------------
# Violation taxonomy endpoint — surface vocabulary for dashboards/bridges
# ---------------------------------------------------------------------------


async def http_taxonomy(request):
    """Return the violation taxonomy + reverse-lookup index as JSON.

    Lets the dashboard (and any other consumer) classify Watcher findings,
    Sentinel findings, and broadcast events into violation classes
    (CON / INT / ENT / REC / BEH / VOI) without having to ship its own copy
    of the YAML.

    Response shape::

        {
            "success": true,
            "version": 1,
            "classes": [{ "id": "INT", "name": "Integrity", ... }, ...],
            "reverse": {
                "watcher_patterns": {"P010": "INT", "P011": "INT", ...},
                "sentinel_findings": {"coordinated_degradation": "CON", ...},
                "broadcast_events": {"identity_drift": "CON", ...}
            }
        }

    Best-effort: if the taxonomy file is missing or malformed, returns a
    success=false response with an empty taxonomy rather than 500. The
    dashboard renders fine without classification — class badges just
    don't appear.
    """
    if not access._check_http_auth(request, http_api_token=os.getenv("UNITARES_HTTP_API_TOKEN")):
        return access._http_unauthorized()

    try:
        from src import violation_taxonomy as taxonomy_mod
        data = taxonomy_mod.load_taxonomy()
        # Build reverse index (taxonomy.py keeps it private; reconstruct here
        # so we don't depend on its internal _get_reverse implementation).
        reverse: dict = {
            "watcher_patterns": {},
            "sentinel_findings": {},
            "broadcast_events": {},
        }
        for cls in data.get("classes", []):
            cid = cls["id"]
            for kind in reverse:
                for sid in cls.get("surfaces", {}).get(kind, []):
                    reverse[kind][sid] = cid
        return JSONResponse({
            "success": True,
            "version": data.get("version"),
            "classes": data.get("classes", []),
            "reverse": reverse,
        })
    except Exception as exc:
        logger.warning("http_taxonomy failed: %s", exc)
        return JSONResponse({
            "success": False,
            "error": str(exc),
            "classes": [],
            "reverse": {
                "watcher_patterns": {},
                "sentinel_findings": {},
                "broadcast_events": {},
            },
        })
