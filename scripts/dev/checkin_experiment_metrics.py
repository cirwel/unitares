#!/usr/bin/env python3
"""Live-session check-in experiment report (#3460 step 2, item 5).

Computes per-variant metrics for one ``experiment_id`` without pooling across
experiment stages:

  * Exposed live sessions (including sessions with zero check-in calls), linked
    across pre-onboard transport session headers and post-onboard identities.
  * Within-session repeat rate (agent-authored check-ins only; hook/substrate
    check-ins and idempotent checkpoint replays excluded and disclosed).
  * Evidence-backed closure among due forecasts (cohort anchored on
    ``due_at <= as_of`` to prevent right-censoring and early-closure bias;
    self-graded ``claim_only`` / ``self_report_with_refs`` closures reported
    separately and excluded from evidence-backed closure).
  * Missed actionable advice:
      1. ``unsurfaced_actionable_advice`` (computed actionable recommendation
         omitted from the served reply),
      2. ``missed_interventions`` (in-session post-advice escalation to pause
         or corroborated bad outcome without an intervening verification,
         review, or recovery call), and
      3. ``unwarned_adverse_sessions`` (exposed sessions experiencing a
         corroborated bad outcome with no prior actionable advice).
  * Grounded records (corroborated non-auto outcomes and evidence-backed
    forecast closures, excluding self-reported ``recent_tool_results``)
    alongside KG write rates, for the item 5 failure checks ("wording raises
    calls without raising grounded records" and "removing default advice
    increases missed interventions").

Statistical deciding thresholds and sample-size floors are operator-reserved
(``AGENTS.md`` *Measurement authority*); ``arm_comparisons`` reports exact
counts, medians, rates, and descriptive deltas only.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
from statistics import median
import sys
from typing import Any, Optional

_REPO_ROOT = str(Path(__file__).resolve().parent.parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from src.checkin_experiment import (  # noqa: E402
    BASELINE_WORDING_VARIANT,
    CHECKIN_EVENT_TYPE,
    DEFAULT_EXPERIMENT_ID,
    EXPOSURE_EVENT_TYPE,
    FORECAST_EVENT_TYPE,
    is_wording_exposure_surface,
)

EVIDENCE_BACKED_GRADES = frozenset(
    {"tool_observed", "substrate_observed", "externally_verified"}
)
UNVERIFIED_CLOSURE_GRADES = frozenset({"claim_only", "self_report_with_refs"})
AGENT_CHECKIN_EPISTEMIC_CLASSES = frozenset({"agent_report", "prediction"})

NON_ADOPTER_SPAWN_REASONS = frozenset(
    {
        "dispatch_beam_harness",
        "dispatch_beam_harness_wiring_test",
        "dispatch_beam_codex_harness",
        "dispatch_beam_agy_harness",
        "operator_credential",
        "dialectic_reviewer",
        "burnin_probe",
        "perf_profile_load",
        "scheduled_kg_audit",
        "orchestrated_thread_anchor",
        "auto_onboard_no_session",
        "compaction",
        "rename_from_anon",
    }
)
NON_ADOPTER_CAPABILITY_TAGS = frozenset(
    {"persistent", "autonomous", "embodied", "protected"}
)
AUTO_OUTCOME_SOURCES = frozenset({"auto_checkin", "trajectory_self_validation"})
# Matches REST _extract_client_session_id fallback f"http:{host}:{str(uuid4())[:12]}"
# (where host may be IPv4, IPv6 such as ::1, or "unknown", and uuid[:12] is 8hex-3hex).
_HTTP_SYNTHETIC_SID_RE = re.compile(r"^http:.+:(?:[0-9a-f]{8}-[0-9a-f]{3}|[0-9a-f]{8,32})$")
_HEX6_RE = re.compile(r"^[0-9a-f]{6}$")
_MCP_DOMAIN_HEX = b"unitares.checkin_exp.mcp_session_id.v1\x00".hex()
_XSID_DOMAIN_HEX = b"unitares.checkin_exp.x_session_id.v1\x00".hex()


def _transport_digest_candidates(raw_sid: str) -> list[str]:
    """Candidate exposure session refs for raw MCP/HTTP transport session keys."""
    out = [raw_sid]
    if raw_sid.startswith(("csid:", "xsid:", "mcpsid:")):
        return out
    if raw_sid.startswith("mcp:") and len(raw_sid) > 4:
        mcp_raw = raw_sid[4:]
        d = hashlib.sha256(b"unitares.checkin_exp.mcp_session_id.v1\x00" + mcp_raw.encode("utf-8")).hexdigest()[:24]
        out.append(f"mcpsid:{d}")
    d_x = hashlib.sha256(b"unitares.checkin_exp.x_session_id.v1\x00" + raw_sid.encode("utf-8")).hexdigest()[:24]
    out.append(f"xsid:{d_x}")
    return out


def _is_transport_synthesized_session_id(raw_sid: str) -> bool:
    """True when ``raw_sid`` is a server-generated fallback rather than a caller session id.

    Covers ``http:<host>:<id>`` (REST ``_extract_client_session_id`` fallback),
    ``stdio`` / ``stdio:<pid>``, ``sse:...``, ``oauth:...``, and ``<ip_or_host>:<ua6>``
    (``ip_ua_fingerprint``), none of which is recorded as a session key on
    ``checkin_experiment.exposure.v1``.
    """
    if not raw_sid or raw_sid.startswith(("csid:", "xsid:", "mcpsid:", "agent-")):
        return False
    if _HTTP_SYNTHETIC_SID_RE.match(raw_sid):
        return True
    if raw_sid == "stdio" or raw_sid.startswith(("stdio:", "sse:", "oauth:")):
        return True
    parts = raw_sid.split(":")
    for idx in range(1, len(parts)):
        ua_candidate = parts[idx]
        if not _HEX6_RE.fullmatch(ua_candidate):
            continue
        host_candidate = ":".join(parts[:idx]).strip("[]")
        if host_candidate in {"localhost", "unknown"}:
            return True
        try:
            ipaddress.ip_address(host_candidate)
            return True
        except ValueError:
            continue
    return False
CONTROLLED_FIXTURE_FLAGS = frozenset(
    {
        "synthetic_calibration_fixture",
        "do_not_use_for_live_validation",
        "synthetic_negative_control",
        "do_not_persist",
        "calibration_excluded",
    }
)


def normalize_utc_timestamp(value: Any, *, name: str) -> datetime:
    """Parse an ISO-8601 string or aware ``datetime`` into UTC."""
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"{name} must be an ISO-8601 timestamp") from exc
    elif isinstance(value, datetime):
        parsed = value
    else:
        raise ValueError(f"{name} must be a datetime or ISO-8601 string")
    if parsed.tzinfo is None:
        raise ValueError(f"{name} must include an explicit UTC offset")
    return parsed.astimezone(timezone.utc)


def _decode_json_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, Mapping):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            loaded = json.loads(raw)
            return dict(loaded) if isinstance(loaded, Mapping) else {}
        except Exception:
            return {}
    return {}


def _decode_json_list(raw: Any) -> list[Any]:
    if isinstance(raw, (list, tuple)):
        return list(raw)
    if isinstance(raw, str) and raw.strip():
        try:
            loaded = json.loads(raw)
            return list(loaded) if isinstance(loaded, list) else []
        except Exception:
            return []
    return []


def _truthy_flag(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "t", "yes", "y"}
    return False


def is_controlled_fixture_detail(detail: Mapping[str, Any]) -> bool:
    """True when ``detail`` marks a synthetic/fixture outcome excluded from live reads.

    Note: ``calibration_excluded`` is NOT checked blindly when its only reason
    is ``scraped_confidence`` / ``shadow_write`` on an unbound row; however for
    controlled fixtures we inspect explicit ``exclusion_reasons`` first so real
    outcomes stamped for calibration-channel gating are not misread as fixtures
    (the #3180 lesson in ``unitares-eisv-maths``).
    """
    reasons = detail.get("exclusion_reasons")
    if isinstance(reasons, list):
        if "controlled_fixture" in reasons:
            return True
        other_flags = CONTROLLED_FIXTURE_FLAGS - {"calibration_excluded"}
        if any(_truthy_flag(detail.get(flag)) for flag in other_flags):
            return True
        return detail.get("prediction_binding") == "synthetic_negative_control"
    if any(_truthy_flag(detail.get(flag)) for flag in CONTROLLED_FIXTURE_FLAGS):
        return True
    return detail.get("prediction_binding") == "synthetic_negative_control"


def _rate(numerator: int, denominator: int) -> Optional[float]:
    if denominator <= 0:
        return None
    return round(numerator / denominator, 4)


def _delta(candidate: Optional[float], control: Optional[float]) -> Optional[float]:
    if candidate is None or control is None:
        return None
    return round(candidate - control, 4)


@dataclass
class _CanonicalSession:
    session_uid: str
    first_exposed_at: datetime
    variants_seen: set[str] = field(default_factory=set)
    wording_variants_seen: set[str] = field(default_factory=set)
    wording_delivered: bool = False
    first_wording_delivered_at: Optional[datetime] = None
    agent_ids: set[str] = field(default_factory=set)
    session_refs: set[str] = field(default_factory=set)
    transport_refs: set[str] = field(default_factory=set)
    surfaces: set[str] = field(default_factory=set)


def _classify_non_adopter_reason(
    agent_ids: Iterable[str],
    agents_by_id: Mapping[str, Mapping[str, Any]],
    identities_by_agent: Mapping[str, Mapping[str, Any]],
) -> Optional[str]:
    """Classify non-adopter infrastructure sessions strictly by capabilities and spawn_reason.

    Fleet neutrality: never filter or branch on agent labels, resident rosters,
    or label prefixes; renaming an agent must never change cohort membership.
    """
    for aid in sorted(agent_ids):
        agent = agents_by_id.get(aid) or {}
        spawn_reason = str(agent.get("spawn_reason") or "").strip()
        if spawn_reason in NON_ADOPTER_SPAWN_REASONS:
            return f"spawn_reason:{spawn_reason}"
        ident = identities_by_agent.get(aid) or {}
        meta = _decode_json_dict(ident.get("metadata"))
        tags = [str(t).strip().lower() for t in _decode_json_list(meta.get("tags")) if t]
        for tag in tags:
            if tag in NON_ADOPTER_CAPABILITY_TAGS or tag.startswith("cadence."):
                return f"capability_tag:{tag}"
    return None


def _is_intervention_response_call(tool_row: Mapping[str, Any]) -> bool:
    """True when ``tool_row`` is a verification, recovery, or review move after advice."""
    if not tool_row.get("success", True):
        return False
    tool_name = str(tool_row.get("tool_name") or "")
    payload = _decode_json_dict(tool_row.get("payload"))
    canonical = str(payload.get("canonical_tool") or tool_name)
    action = str(payload.get("action") or "").lower()
    if tool_name in {"check_working_state", "get_governance_metrics", "self_recovery", "consult"}:
        return True
    if canonical in {"get_governance_metrics", "self_recovery", "consult"}:
        return True
    if tool_name in {"request_review", "request_dialectic_review"}:
        return True
    if canonical == "dialectic" and action in {"request", "thesis", "quick", "consult"}:
        return True
    return False


def _is_kg_write_call(tool_row: Mapping[str, Any]) -> bool:
    if not tool_row.get("success", True):
        return False
    tool_name = str(tool_row.get("tool_name") or "")
    if tool_name in {"store_finding", "update_finding", "store_knowledge_graph", "leave_note"}:
        return True
    payload = _decode_json_dict(tool_row.get("payload"))
    canonical = str(payload.get("canonical_tool") or tool_name)
    action = str(payload.get("action") or "").lower()
    return canonical == "knowledge" and action in {"store", "update", "note"}


def compute_checkin_experiment_report(
    *,
    experiment_id: str,
    window_start: datetime,
    window_end: datetime,
    as_of: datetime,
    exposures: Sequence[Mapping[str, Any]],
    checkins: Sequence[Mapping[str, Any]] = (),
    forecasts: Sequence[Mapping[str, Any]] = (),
    bindings: Sequence[Mapping[str, Any]] = (),
    outcomes: Sequence[Mapping[str, Any]] = (),
    tool_calls: Sequence[Mapping[str, Any]] = (),
    agents_by_id: Mapping[str, Mapping[str, Any]] = (),
    identities_by_agent: Mapping[str, Mapping[str, Any]] = (),
) -> dict[str, Any]:
    """Pure, deterministic evaluation of one check-in experiment window."""
    if not experiment_id or not experiment_id.strip():
        raise ValueError("experiment_id must be non-empty")
    if window_start >= window_end:
        raise ValueError("window_start must be earlier than window_end")
    if as_of < window_end:
        raise ValueError("as_of must be at or after window_end")

    agents_map = dict(agents_by_id) if isinstance(agents_by_id, Mapping) else {}
    identities_map = dict(identities_by_agent) if isinstance(identities_by_agent, Mapping) else {}

    # 1. Link exposure rows into canonical live sessions without transitive bridges:
    #    - Concrete (agent_id, csid) pairs form distinct sessions (so two
    #      start_session(force_new=true) runs over one persistent MCP transport or
    #      one resumed agent_id across processes never collapse together).
    #    - Partial rows (csid-only, agent-only, or pre-onboard transport-only)
    #      fold into the matching concrete session when one exists, or stand
    #      alone when the session ended before onboarding/calling.
    experiment_varies_wording = False
    distinct_wordings_in_stage: set[str] = set()
    for src_rows, ts_name in ((exposures, "exposure.ts"), (checkins, "event.ts")):
        for r_probe in src_rows:
            probe_payload = _decode_json_dict(r_probe.get("payload"))
            if probe_payload.get("experiment_id") != experiment_id:
                continue
            # Direct callers can supply a longer history than the SQL adapter.
            if normalize_utc_timestamp(r_probe["ts"], name=ts_name) > as_of:
                continue
            if probe_payload.get("experiment_varies_wording") is True:
                experiment_varies_wording = True
            for w_key in ("assigned_wording_variant", "wording_variant"):
                w_raw = probe_payload.get(w_key)
                if isinstance(w_raw, str) and w_raw.strip():
                    w_norm = w_raw.strip()
                    distinct_wordings_in_stage.add(w_norm)
                    if w_norm != BASELINE_WORDING_VARIANT:
                        experiment_varies_wording = True
    if len(distinct_wordings_in_stage) > 1:
        experiment_varies_wording = True

    sessions_by_root: dict[str, _CanonicalSession] = {}
    csid_only_rows: list[tuple[datetime, str, Optional[str], str, Optional[str], bool, str]] = []
    agent_only_rows: list[tuple[datetime, str, Optional[str], str, Optional[str], bool, str]] = []
    transport_only_rows: list[tuple[datetime, str, str, Optional[str], bool, str]] = []

    def _touch_session(
        uid: str,
        ts: datetime,
        *,
        agent_id: Optional[str] = None,
        csid: Optional[str] = None,
        transport_ref: Optional[str] = None,
        variant: Optional[str],
        wording_variant: Optional[str] = None,
        wording_delivered: bool = True,
        surface: str,
    ) -> _CanonicalSession:
        sess = sessions_by_root.get(uid)
        if sess is None:
            sess = _CanonicalSession(session_uid=uid, first_exposed_at=ts)
            sessions_by_root[uid] = sess
        elif ts < sess.first_exposed_at:
            sess.first_exposed_at = ts
        if variant:
            sess.variants_seen.add(variant)
        if wording_delivered:
            sess.wording_delivered = True
            if (
                sess.first_wording_delivered_at is None
                or ts < sess.first_wording_delivered_at
            ):
                sess.first_wording_delivered_at = ts
            if wording_variant:
                sess.wording_variants_seen.add(wording_variant)
        if agent_id:
            sess.agent_ids.add(agent_id)
        if csid:
            sess.session_refs.add(csid)
        if transport_ref:
            sess.transport_refs.add(transport_ref)
        sess.surfaces.add(surface)
        return sess

    for idx, row in enumerate(exposures):
        payload = _decode_json_dict(row.get("payload"))
        if payload.get("experiment_id") != experiment_id:
            continue
        ts = normalize_utc_timestamp(row["ts"], name="exposure.ts")
        if ts > as_of:
            continue
        agent_id = str(row["agent_id"]).strip() if row.get("agent_id") else None
        session_ref = str(row["session_id"]).strip() if row.get("session_id") else None
        is_transport_sid = bool(
            session_ref and session_ref.startswith(("xsid:", "mcpsid:"))
        )
        csid = session_ref if (session_ref and not is_transport_sid) else None
        transport_ref = (
            str(payload["transport_session_ref"]).strip()
            if payload.get("transport_session_ref")
            else (session_ref if is_transport_sid else None)
        )
        variant = str(payload.get("variant") or "unknown").strip()
        wording_v = (
            str(payload["wording_variant"]).strip()
            if payload.get("wording_variant")
            else None
        )
        surface = str(payload.get("exposure_surface") or "unknown").strip()
        if "wording_delivered" in payload:
            row_wd = payload.get("wording_delivered") is True
        elif experiment_varies_wording:
            row_wd = is_wording_exposure_surface(surface)
        else:
            row_wd = True

        if agent_id and csid:
            _touch_session(
                f"agent_csid:{agent_id}:{csid}",
                ts,
                agent_id=agent_id,
                csid=csid,
                transport_ref=transport_ref,
                variant=variant,
                wording_variant=wording_v,
                wording_delivered=row_wd,
                surface=surface,
            )
        elif csid:
            csid_only_rows.append((ts, csid, transport_ref, variant, wording_v, row_wd, surface))
        elif agent_id:
            agent_only_rows.append((ts, agent_id, transport_ref, variant, wording_v, row_wd, surface))
        elif transport_ref:
            transport_only_rows.append((ts, transport_ref, variant, wording_v, row_wd, surface))
        else:
            _touch_session(
                f"anon_row:{idx}",
                ts,
                variant=variant,
                wording_variant=wording_v,
                wording_delivered=row_wd,
                surface=surface,
            )

    existing_for_csid: dict[str, list[_CanonicalSession]] = defaultdict(list)
    for sess in sessions_by_root.values():
        for sref in sess.session_refs:
            existing_for_csid[sref].append(sess)
    for sref in existing_for_csid:
        existing_for_csid[sref].sort(key=lambda s: s.first_exposed_at)

    for ts, csid, transport_ref, variant, wording_v, row_wd, surface in csid_only_rows:
        candidates = existing_for_csid.get(csid)
        if candidates:
            target = candidates[0]
            _touch_session(
                target.session_uid,
                ts,
                csid=csid,
                transport_ref=transport_ref,
                variant=variant,
                wording_variant=wording_v,
                wording_delivered=row_wd,
                surface=surface,
            )
        else:
            sess = _touch_session(
                f"csid:{csid}",
                ts,
                csid=csid,
                transport_ref=transport_ref,
                variant=variant,
                wording_variant=wording_v,
                wording_delivered=row_wd,
                surface=surface,
            )
            if sess not in existing_for_csid[csid]:
                existing_for_csid[csid].append(sess)

    existing_for_agent: dict[str, list[_CanonicalSession]] = defaultdict(list)
    for sess in sessions_by_root.values():
        for aid in sess.agent_ids:
            existing_for_agent[aid].append(sess)
    for aid in existing_for_agent:
        existing_for_agent[aid].sort(key=lambda s: s.first_exposed_at)

    for ts, agent_id, transport_ref, variant, wording_v, row_wd, surface in agent_only_rows:
        candidates = existing_for_agent.get(agent_id)
        if candidates:
            matching_t = (
                [s for s in candidates if transport_ref in s.transport_refs]
                if transport_ref
                else []
            )
            pool = matching_t or candidates
            prior = [s for s in pool if s.first_exposed_at <= ts]
            target = prior[-1] if prior else pool[0]
            _touch_session(
                target.session_uid,
                ts,
                agent_id=agent_id,
                transport_ref=transport_ref,
                variant=variant,
                wording_variant=wording_v,
                wording_delivered=row_wd,
                surface=surface,
            )
        else:
            sess = _touch_session(
                f"agent_only:{agent_id}",
                ts,
                agent_id=agent_id,
                transport_ref=transport_ref,
                variant=variant,
                wording_variant=wording_v,
                wording_delivered=row_wd,
                surface=surface,
            )
            if sess not in existing_for_agent[agent_id]:
                existing_for_agent[agent_id].append(sess)

    existing_for_transport: dict[str, list[_CanonicalSession]] = defaultdict(list)
    for sess in sessions_by_root.values():
        for tref in sess.transport_refs:
            existing_for_transport[tref].append(sess)
    for tref in existing_for_transport:
        existing_for_transport[tref].sort(key=lambda s: s.first_exposed_at)

    for ts, transport_ref, variant, wording_v, row_wd, surface in transport_only_rows:
        candidates = existing_for_transport.get(transport_ref)
        if candidates:
            # Pre-onboard or reconnect discovery attaches to the session on that
            # transport. Undelivered rows (row_wd=False) carry the placeholder
            # "baseline" label without showing wording and must not contaminate a
            # concrete session's arm. When wording WAS delivered and matches the
            # concrete session's wording (e.g. Step 2 / Step 4 fixed wording, or
            # same-arm Step 3 reconnect), it does not contaminate the arm; if
            # delivered wording differed, record variant drift.
            target = candidates[0]
            if not row_wd:
                record_arm = variant if not target.variants_seen else None
            else:
                record_arm = (
                    variant
                    if (
                        not wording_v
                        or not target.wording_variants_seen
                        or wording_v not in target.wording_variants_seen
                    )
                    else None
                )
            _touch_session(
                target.session_uid,
                ts,
                transport_ref=transport_ref,
                variant=record_arm,
                wording_variant=wording_v,
                wording_delivered=row_wd,
                surface=surface,
            )
        else:
            sess = _touch_session(
                f"transport:{transport_ref}",
                ts,
                transport_ref=transport_ref,
                variant=variant,
                wording_variant=wording_v,
                wording_delivered=row_wd,
                surface=surface,
            )
            if sess not in existing_for_transport[transport_ref]:
                existing_for_transport[transport_ref].append(sess)

    # Index lookup maps for attaching downstream events to canonical sessions.
    by_pair_sessions: dict[tuple[str, str], list[_CanonicalSession]] = defaultdict(list)
    by_session_ref: dict[str, list[_CanonicalSession]] = defaultdict(list)
    by_agent_sessions: dict[str, list[_CanonicalSession]] = defaultdict(list)
    for sess in sessions_by_root.values():
        for sref in sess.session_refs:
            by_session_ref[sref].append(sess)
            for aid in sess.agent_ids:
                if sess not in by_pair_sessions[(aid, sref)]:
                    by_pair_sessions[(aid, sref)].append(sess)
        for tref in sess.transport_refs:
            if sess not in by_session_ref[tref]:
                by_session_ref[tref].append(sess)
            for aid in sess.agent_ids:
                if sess not in by_pair_sessions[(aid, tref)]:
                    by_pair_sessions[(aid, tref)].append(sess)
        for aid in sess.agent_ids:
            by_agent_sessions[aid].append(sess)
    for pair_key in by_pair_sessions:
        by_pair_sessions[pair_key].sort(key=lambda s: s.first_exposed_at)
    for sref in by_session_ref:
        by_session_ref[sref].sort(key=lambda s: s.first_exposed_at)
    for aid in by_agent_sessions:
        by_agent_sessions[aid].sort(key=lambda s: s.first_exposed_at)

    def _pick_by_time(
        candidates: Sequence[_CanonicalSession], event_ts: datetime
    ) -> Optional[str]:
        prior = [s for s in candidates if s.first_exposed_at <= event_ts]
        if not prior:
            return None
        return prior[-1].session_uid

    def _resolve_event_session(
        agent_id: Optional[str], session_id: Optional[str], event_ts: datetime
    ) -> Optional[str]:
        if session_id:
            for candidate_sid in _transport_digest_candidates(session_id):
                if agent_id and (agent_id, candidate_sid) in by_pair_sessions:
                    return _pick_by_time(by_pair_sessions[(agent_id, candidate_sid)], event_ts)
                if candidate_sid in by_session_ref:
                    return _pick_by_time(by_session_ref[candidate_sid], event_ts)
            # Server-synthesized fallback ids (e.g. REST http:<host>:<id>,
            # ip_ua_fingerprint, stdio:<pid>) carry no caller session boundary;
            # resolve via agent_id when present. Real unmatched session ids stay
            # isolated and never cross-attribute across sessions.
            if not _is_transport_synthesized_session_id(session_id):
                return None
        if agent_id and agent_id in by_agent_sessions:
            return _pick_by_time(by_agent_sessions[agent_id], event_ts)
        return None

    # Record variant drift if a downstream check-in or forecast reported another variant.
    pre_window_events_excluded = 0
    earliest_agent_checkin_by_uid: dict[str, datetime] = {}
    for is_checkin_list, ev_list in ((True, checkins), (False, forecasts)):
        for row in ev_list:
            payload = _decode_json_dict(row.get("payload"))
            if payload.get("experiment_id") != experiment_id:
                continue
            ev_ts = normalize_utc_timestamp(row["ts"], name="event.ts")
            if ev_ts > as_of:
                continue
            aid = str(row["agent_id"]).strip() if row.get("agent_id") else None
            sid = str(row["session_id"]).strip() if row.get("session_id") else None
            uid = _resolve_event_session(aid, sid, ev_ts)
            if uid is None:
                pre_window_events_excluded += 1
                continue
            variant = str(payload.get("variant") or "").strip()
            if variant:
                sessions_by_root[uid].variants_seen.add(variant)
            if is_checkin_list:
                if (
                    payload.get("wording_delivered") is True
                    and payload.get("wording_variant")
                ):
                    sessions_by_root[uid].wording_variants_seen.add(
                        str(payload["wording_variant"]).strip()
                    )
                ep_cls = str(payload.get("epistemic_class") or "agent_report")
                if ep_cls in AGENT_CHECKIN_EPISTEMIC_CLASSES:
                    prev_min = earliest_agent_checkin_by_uid.get(uid)
                    if prev_min is None or ev_ts < prev_min:
                        earliest_agent_checkin_by_uid[uid] = ev_ts

    # 2. Apply enrollment window [window_start, window_end) and cohort eligibility.
    attrition_by_reason: dict[str, int] = Counter()
    outside_window_sessions = 0
    mixed_variant_sessions = 0
    # Only delivery exposure rows establish enrollment. A check-in may
    # report delivery from memory even when that exposure write failed.
    wording_exclusions = {
        "no_delivery_row_no_checkin": 0,
        "no_delivery_row_with_checkin": 0,
        "first_delivery_row_after_checkin": 0,
    }
    eligible_sessions: dict[str, tuple[_CanonicalSession, str]] = {}

    def _session_enrollment_ts(sess: _CanonicalSession) -> datetime:
        if experiment_varies_wording and sess.first_wording_delivered_at is not None:
            return sess.first_wording_delivered_at
        return sess.first_exposed_at

    for uid, sess in sorted(sessions_by_root.items()):
        enrollment_ts = _session_enrollment_ts(sess)
        if not (window_start <= enrollment_ts < window_end):
            outside_window_sessions += 1
            continue
        non_adopter = _classify_non_adopter_reason(
            sess.agent_ids, agents_map, identities_map
        )
        if non_adopter is not None:
            attrition_by_reason[non_adopter] += 1
            continue
        if len(sess.variants_seen) != 1 or len(sess.wording_variants_seen) > 1:
            mixed_variant_sessions += 1
            continue
        if experiment_varies_wording:
            first_c_ts = earliest_agent_checkin_by_uid.get(uid)
            if not sess.wording_delivered:
                key = "no_delivery_row_no_checkin" if first_c_ts is None else "no_delivery_row_with_checkin"
                wording_exclusions[key] += 1
                continue
            if (
                first_c_ts is not None
                and sess.first_wording_delivered_at is not None
                and first_c_ts < sess.first_wording_delivered_at
            ):
                wording_exclusions["first_delivery_row_after_checkin"] += 1
                continue
        variant_name = next(iter(sess.variants_seen))
        eligible_sessions[uid] = (sess, variant_name)

    # 3. Collect per-session check-ins, forecasts, outcomes, and tool calls up to as_of.
    #    In wording-varying stages, activity before first_wording_delivered_at occurred
    #    prior to treatment exposure and is excluded.
    session_agent_checkins: dict[str, list[dict[str, Any]]] = defaultdict(list)
    session_seen_checkpoints: dict[str, set[str]] = defaultdict(set)
    session_hook_checkins: Counter[str] = Counter()

    for row in checkins:
        payload = _decode_json_dict(row.get("payload"))
        if payload.get("experiment_id") != experiment_id:
            continue
        ev_ts = normalize_utc_timestamp(row["ts"], name="checkin.ts")
        if ev_ts > as_of:
            continue
        aid = str(row["agent_id"]).strip() if row.get("agent_id") else None
        sid = str(row["session_id"]).strip() if row.get("session_id") else None
        uid = _resolve_event_session(aid, sid, ev_ts)
        if uid not in eligible_sessions:
            continue
        if ev_ts < _session_enrollment_ts(eligible_sessions[uid][0]):
            continue
        ep_class = str(payload.get("epistemic_class") or "agent_report")
        if ep_class not in AGENT_CHECKIN_EPISTEMIC_CLASSES:
            session_hook_checkins[uid] += 1
            continue
        cp_key = str(payload.get("checkpoint_id") or row.get("event_id") or id(row))
        if cp_key in session_seen_checkpoints[uid]:
            continue
        session_seen_checkpoints[uid].add(cp_key)
        session_agent_checkins[uid].append({"ts": ev_ts, "payload": payload})

    for uid in session_agent_checkins:
        session_agent_checkins[uid].sort(key=lambda item: item["ts"])

    # Index bindings by (agent_id, prediction_id) and also prediction_id alone for
    # authorized-successor / external closure attribution (#3460 item 4).
    bindings_by_pair: dict[tuple[str, str], dict[str, Any]] = {}
    bindings_by_pid: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for brow in bindings:
        b_aid = str(brow.get("agent_id") or "").strip()
        b_pid = str(brow.get("prediction_id") or "").strip()
        if not b_pid:
            continue
        b_ts = normalize_utc_timestamp(
            brow["canonical_outcome_ts"], name="binding.canonical_outcome_ts"
        )
        if b_ts > as_of:
            continue
        b_detail = _decode_json_dict(brow.get("canonical_detail"))
        record = {
            "agent_id": b_aid,
            "prediction_id": b_pid,
            "outcome_ts": b_ts,
            "is_bad": bool(brow.get("canonical_is_bad", False)),
            "detail": b_detail,
            "grade": str(b_detail.get("corroboration_grade") or "").strip().lower(),
            "is_fixture": is_controlled_fixture_detail(b_detail),
        }
        if b_aid:
            bindings_by_pair[(b_aid, b_pid)] = record
        bindings_by_pid[b_pid].append(record)

    session_forecasts: dict[str, list[dict[str, Any]]] = defaultdict(list)
    seen_forecast_ids: set[tuple[str, str]] = set()
    non_advertised_forecasts_excluded = 0
    hook_forecasts_excluded = 0

    for frow in forecasts:
        payload = _decode_json_dict(frow.get("payload"))
        if payload.get("experiment_id") != experiment_id:
            continue
        ev_ts = normalize_utc_timestamp(frow["ts"], name="forecast.ts")
        if ev_ts > as_of:
            continue
        aid = str(frow["agent_id"]).strip() if frow.get("agent_id") else None
        sid = str(frow["session_id"]).strip() if frow.get("session_id") else None
        uid = _resolve_event_session(aid, sid, ev_ts)
        if uid not in eligible_sessions:
            continue
        if ev_ts < _session_enrollment_ts(eligible_sessions[uid][0]):
            continue
        if str(payload.get("source") or "advertised") != "advertised":
            non_advertised_forecasts_excluded += 1
            continue
        ep_class = str(payload.get("epistemic_class") or "agent_report")
        if ep_class not in AGENT_CHECKIN_EPISTEMIC_CLASSES:
            hook_forecasts_excluded += 1
            continue
        pid = str(payload.get("prediction_id") or "").strip()
        if not pid or (uid, pid) in seen_forecast_ids:
            continue
        seen_forecast_ids.add((uid, pid))
        minted_at = normalize_utc_timestamp(
            payload.get("minted_at") or frow["ts"], name="forecast.minted_at"
        )
        due_at = normalize_utc_timestamp(payload["due_at"], name="forecast.due_at")
        binding = bindings_by_pair.get((aid or "", pid))
        if binding is None and bindings_by_pid.get(pid):
            binding = min(bindings_by_pid[pid], key=lambda item: item["outcome_ts"])
        session_forecasts[uid].append(
            {
                "prediction_id": pid,
                "agent_id": aid,
                "minted_at": minted_at,
                "due_at": due_at,
                "binding": binding,
            }
        )

    session_outcomes: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for orow in outcomes:
        o_ts = normalize_utc_timestamp(orow["ts"], name="outcome.ts")
        if o_ts > as_of:
            continue
        aid = str(orow["agent_id"]).strip() if orow.get("agent_id") else None
        sid = str(orow["session_id"]).strip() if orow.get("session_id") else None
        uid = _resolve_event_session(aid, sid, o_ts)
        if uid not in eligible_sessions:
            continue
        if o_ts < _session_enrollment_ts(eligible_sessions[uid][0]):
            continue
        detail = _decode_json_dict(orow.get("detail"))
        if is_controlled_fixture_detail(detail):
            continue
        source = str(detail.get("source") or "").strip().lower()
        grade = str(detail.get("corroboration_grade") or "").strip().lower()
        session_outcomes[uid].append(
            {
                "ts": o_ts,
                "is_bad": bool(orow.get("is_bad", False)),
                "is_auto": source in AUTO_OUTCOME_SOURCES,
                "grade": grade,
                "evidence_backed": grade in EVIDENCE_BACKED_GRADES,
            }
        )
    for uid in session_outcomes:
        session_outcomes[uid].sort(key=lambda item: item["ts"])

    session_tools: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for trow in tool_calls:
        t_ts = normalize_utc_timestamp(trow["ts"], name="tool_usage.ts")
        if t_ts > as_of:
            continue
        aid = str(trow["agent_id"]).strip() if trow.get("agent_id") else None
        sid = str(trow["session_id"]).strip() if trow.get("session_id") else None
        uid = _resolve_event_session(aid, sid, t_ts)
        if uid not in eligible_sessions:
            continue
        if t_ts < _session_enrollment_ts(eligible_sessions[uid][0]):
            continue
        session_tools[uid].append({**dict(trow), "ts": t_ts})
    for uid in session_tools:
        session_tools[uid].sort(key=lambda item: item["ts"])

    # 4. Aggregate per variant arm.
    uids_by_variant: dict[str, list[str]] = defaultdict(list)
    for uid, (_sess, vname) in eligible_sessions.items():
        uids_by_variant[vname].append(uid)

    variants_report: dict[str, dict[str, Any]] = {}
    for vname in sorted(uids_by_variant):
        uids = uids_by_variant[vname]
        exposed_n = len(uids)
        zero_call_n = 0
        calling_n = 0
        repeat_n = 0
        calling_counts: list[int] = []
        agent_checkins_total = 0
        hook_checkins_total = 0

        forecasts_minted_total = 0
        forecasts_not_yet_due = 0
        due_forecasts = 0
        evidence_backed_closed = 0
        self_graded_closed = 0
        late_closed_after_due = 0
        fixture_closed_excluded = 0
        unresolved_due = 0

        actionable_checkins = 0
        unsurfaced_advice = 0
        sessions_with_advice = 0
        missed_interventions = 0
        unwarned_adverse_sessions = 0

        grounded_outcome_records = 0
        submitted_tool_result_checkins = 0
        sessions_with_grounded = 0
        sessions_with_kg_write = 0

        for uid in uids:
            c_rows = session_agent_checkins.get(uid, [])
            f_rows = session_forecasts.get(uid, [])
            o_rows = session_outcomes.get(uid, [])
            t_rows = session_tools.get(uid, [])
            hook_checkins_total += session_hook_checkins.get(uid, 0)

            n_calls = len(c_rows)
            agent_checkins_total += n_calls
            if n_calls == 0:
                zero_call_n += 1
            else:
                calling_n += 1
                calling_counts.append(n_calls)
                if n_calls >= 2:
                    repeat_n += 1

            session_has_evidence_closure = False
            for f_item in f_rows:
                binding = f_item["binding"]
                if binding is not None and binding["is_fixture"]:
                    fixture_closed_excluded += 1
                    continue
                forecasts_minted_total += 1
                if f_item["due_at"] > as_of:
                    forecasts_not_yet_due += 1
                    continue
                due_forecasts += 1
                if binding is None:
                    unresolved_due += 1
                    continue
                if binding["outcome_ts"] > f_item["due_at"]:
                    late_closed_after_due += 1
                    continue
                if binding["grade"] in EVIDENCE_BACKED_GRADES:
                    evidence_backed_closed += 1
                    session_has_evidence_closure = True
                else:
                    self_graded_closed += 1

            # Actionable advice & missed interventions within session
            advice_times: list[datetime] = []
            for c_item in c_rows:
                cp = c_item["payload"]
                if (
                    cp.get("submitted_tool_results") is True
                    or cp.get("has_tool_evidence") is True
                ):
                    submitted_tool_result_checkins += 1
                if cp.get("actionable_computed") is True:
                    actionable_checkins += 1
                    advice_times.append(c_item["ts"])
                    if cp.get("advice_surfaced") is not True:
                        unsurfaced_advice += 1

            corroborated_non_auto_outcomes = [
                o for o in o_rows if not o["is_auto"] and o["evidence_backed"]
            ]
            corroborated_bad_outcomes = [
                o for o in corroborated_non_auto_outcomes if o["is_bad"]
            ]
            grounded_outcome_records += len(corroborated_non_auto_outcomes)

            if advice_times:
                sessions_with_advice += 1
                first_advice_ts = advice_times[0]
                adverse_events: list[datetime] = [
                    o["ts"] for o in corroborated_bad_outcomes if o["ts"] > first_advice_ts
                ]
                for c_item in c_rows:
                    if c_item["ts"] <= first_advice_ts:
                        continue
                    cp = c_item["payload"]
                    if (
                        str(cp.get("effective_action") or "").lower() == "pause"
                        or str(cp.get("raw_action") or "").lower() == "pause"
                        or cp.get("enforced_gate") is True
                    ):
                        adverse_events.append(c_item["ts"])
                if adverse_events:
                    # Check every post-advice adverse episode: each adverse event
                    # must have an intervention after the most recent preceding
                    # actionable advice so an early check never masks a later miss.
                    session_missed = False
                    for adv_ts in sorted(set(adverse_events)):
                        latest_prior_advice_ts = max(
                            a_ts for a_ts in advice_times if a_ts < adv_ts
                        )
                        intervened = any(
                            latest_prior_advice_ts < t["ts"] <= adv_ts
                            and _is_intervention_response_call(t)
                            for t in t_rows
                        )
                        if not intervened:
                            session_missed = True
                            break
                    if session_missed:
                        missed_interventions += 1
                # Also check whether a corroborated bad outcome happened BEFORE any advice!
                if any(o["ts"] < first_advice_ts for o in corroborated_bad_outcomes):
                    unwarned_adverse_sessions += 1
            elif corroborated_bad_outcomes:
                unwarned_adverse_sessions += 1

            # Self-reported recent_tool_results are excluded from grounded records;
            # only corroborated non-auto outcomes and evidence-backed forecast
            # closures count toward grounded_record_session_rate.
            if corroborated_non_auto_outcomes or session_has_evidence_closure:
                sessions_with_grounded += 1

            if any(_is_kg_write_call(t) for t in t_rows):
                sessions_with_kg_write += 1

        p50_calls = float(median(calling_counts)) if calling_counts else None
        served_wordings = sorted(
            {
                wv
                for uid in uids
                for wv in eligible_sessions[uid][0].wording_variants_seen
            }
        )

        variants_report[vname] = {
            "exposed_sessions": exposed_n,
            "wording_variants_served": served_wordings,
            "zero_call_sessions": zero_call_n,
            "sessions_with_checkin": calling_n,
            "checkin_session_rate": _rate(calling_n, exposed_n),
            "agent_checkins_total": agent_checkins_total,
            "checkins_per_calling_session_p50": p50_calls,
            "hook_checkins_excluded": hook_checkins_total,
            "within_session_repeat": {
                "calling_sessions": calling_n,
                "repeat_sessions": repeat_n,
                "conditional_repeat_rate": _rate(repeat_n, calling_n),
                "unconditional_repeat_rate": _rate(repeat_n, exposed_n),
            },
            "due_forecast_closure": {
                "forecasts_minted_total": forecasts_minted_total,
                "forecasts_not_yet_due": forecasts_not_yet_due,
                "due_forecasts": due_forecasts,
                "evidence_backed_closed": evidence_backed_closed,
                "evidence_backed_closure_rate": _rate(evidence_backed_closed, due_forecasts),
                "self_graded_or_unverified_closed": self_graded_closed,
                "late_closed_after_due": late_closed_after_due,
                "fixture_closed_excluded": fixture_closed_excluded,
                "unresolved_due": unresolved_due,
            },
            "missed_actionable_advice": {
                "actionable_checkins": actionable_checkins,
                "unsurfaced_actionable_advice": unsurfaced_advice,
                "unsurfaced_advice_rate": _rate(unsurfaced_advice, actionable_checkins),
                "sessions_with_actionable_advice": sessions_with_advice,
                "missed_interventions": missed_interventions,
                "missed_intervention_rate": _rate(missed_interventions, sessions_with_advice),
                "missed_interventions_per_exposed_session": _rate(
                    missed_interventions, exposed_n
                ),
                "unwarned_adverse_sessions": unwarned_adverse_sessions,
                "unwarned_adverse_rate": _rate(unwarned_adverse_sessions, exposed_n),
            },
            "grounded_records": {
                "grounded_outcome_records": grounded_outcome_records,
                "submitted_tool_result_checkins": submitted_tool_result_checkins,
                "sessions_with_grounded_record": sessions_with_grounded,
                "grounded_record_session_rate": _rate(sessions_with_grounded, exposed_n),
                "sessions_with_kg_write": sessions_with_kg_write,
                "kg_write_session_rate": _rate(sessions_with_kg_write, exposed_n),
            },
        }

    comparisons: dict[str, dict[str, Any]] = {}
    control = variants_report.get("control")
    if control is not None:
        for vname, arm in variants_report.items():
            if vname == "control":
                continue
            call_rate_delta = _delta(
                arm["checkin_session_rate"], control["checkin_session_rate"]
            )
            grounded_rate_delta = _delta(
                arm["grounded_records"]["grounded_record_session_rate"],
                control["grounded_records"]["grounded_record_session_rate"],
            )
            missed_per_exp_delta = _delta(
                arm["missed_actionable_advice"]["missed_interventions_per_exposed_session"],
                control["missed_actionable_advice"]["missed_interventions_per_exposed_session"],
            )
            unsurfaced_delta = _delta(
                arm["missed_actionable_advice"]["unsurfaced_advice_rate"],
                control["missed_actionable_advice"]["unsurfaced_advice_rate"],
            )
            comparisons[f"{vname}_vs_control"] = {
                "authority": "descriptive_only; deciding_thresholds_operator_reserved",
                "checkin_session_rate_delta": call_rate_delta,
                "conditional_repeat_rate_delta": _delta(
                    arm["within_session_repeat"]["conditional_repeat_rate"],
                    control["within_session_repeat"]["conditional_repeat_rate"],
                ),
                "unconditional_repeat_rate_delta": _delta(
                    arm["within_session_repeat"]["unconditional_repeat_rate"],
                    control["within_session_repeat"]["unconditional_repeat_rate"],
                ),
                "evidence_backed_closure_rate_delta": _delta(
                    arm["due_forecast_closure"]["evidence_backed_closure_rate"],
                    control["due_forecast_closure"]["evidence_backed_closure_rate"],
                ),
                "grounded_record_session_rate_delta": grounded_rate_delta,
                "unsurfaced_advice_rate_delta": unsurfaced_delta,
                "missed_intervention_rate_delta": _delta(
                    arm["missed_actionable_advice"]["missed_intervention_rate"],
                    control["missed_actionable_advice"]["missed_intervention_rate"],
                ),
                "missed_interventions_per_exposed_delta": missed_per_exp_delta,
                "unwarned_adverse_rate_delta": _delta(
                    arm["missed_actionable_advice"]["unwarned_adverse_rate"],
                    control["missed_actionable_advice"]["unwarned_adverse_rate"],
                ),
                "directional_flags": {
                    "calls_up_without_grounded_records": bool(
                        call_rate_delta is not None
                        and call_rate_delta > 0.0
                        and grounded_rate_delta is not None
                        and grounded_rate_delta <= 0.0
                    ),
                    "missed_interventions_up": bool(
                        (missed_per_exp_delta is not None and missed_per_exp_delta > 0.0)
                        or (unsurfaced_delta is not None and unsurfaced_delta > 0.0)
                    ),
                },
            }

    return {
        "schema": "unitares.checkin_experiment.report.v1",
        "experiment_id": experiment_id,
        "window": {
            "since": window_start.isoformat(),
            "until": window_end.isoformat(),
            "as_of": as_of.isoformat(),
        },
        "attrition": {
            "total_linked_sessions_seen": len(sessions_by_root),
            "eligible_exposed_sessions": len(eligible_sessions),
            "outside_enrollment_window_sessions": outside_window_sessions,
            "mixed_variant_sessions_excluded": mixed_variant_sessions,
            "unexposed_wording_sessions_excluded": sum(wording_exclusions.values()),
            "wording_exclusions": wording_exclusions,
            "non_adopter_sessions_excluded": dict(sorted(attrition_by_reason.items())),
            "pre_window_or_unlinked_events_excluded": pre_window_events_excluded,
            "non_advertised_forecasts_excluded": non_advertised_forecasts_excluded,
            "hook_forecasts_excluded": hook_forecasts_excluded,
        },
        "variants": variants_report,
        "arm_comparisons": comparisons,
    }


def _open_dict_cursor(conn: Any) -> Any:
    """Open a dict cursor when ``psycopg2.extras.RealDictCursor`` is available, else default cursor."""
    real_dict_cursor = None
    try:
        import importlib

        pg_extras = importlib.import_module("psycopg2.extras")
        real_dict_cursor = getattr(pg_extras, "RealDictCursor", None)
    except ImportError:
        real_dict_cursor = None
    if real_dict_cursor is not None:
        return conn.cursor(cursor_factory=real_dict_cursor)
    return conn.cursor()


def _fetchall_dicts(cur: Any, fallback_columns: Sequence[str]) -> list[dict[str, Any]]:
    """Normalize cursor rows to ``dict`` across ``RealDictCursor``, mock dicts, and tuple cursors."""
    raw_rows = cur.fetchall()
    if not raw_rows:
        return []
    desc = getattr(cur, "description", None)
    col_names: Sequence[str] = (
        [
            col[0] if isinstance(col, (tuple, list)) else getattr(col, "name", str(col))
            for col in desc
        ]
        if isinstance(desc, (tuple, list)) and desc
        else fallback_columns
    )
    rows: list[dict[str, Any]] = []
    for row in raw_rows:
        if isinstance(row, Mapping):
            rows.append(dict(row))
        elif isinstance(row, (tuple, list)) and col_names:
            rows.append(dict(zip(col_names, row)))
        else:
            rows.append(dict(row))
    return rows


def fetch_and_compute_report(
    conn: Any,
    *,
    experiment_id: str,
    window_start: datetime,
    window_end: datetime,
    as_of: Optional[datetime] = None,
) -> dict[str, Any]:
    """Fetch rows for ``experiment_id`` over an open DB-API2 / psycopg2 connection and score."""
    effective_as_of = as_of or max(window_end, datetime.now(timezone.utc))
    # Pull exposures slightly before window_start too so pre-window sessions are
    # recognized and cleanly excluded rather than misread as unlinked events.
    lookback_start = window_start - timedelta(days=7)

    with _open_dict_cursor(conn) as cur:
        cur.execute(
            """
            SELECT ts, event_id::text AS event_id, agent_id, session_id, event_type, payload
            FROM audit.events
            WHERE ts >= %(lookback_start)s
              AND ts <= %(as_of)s
              AND event_type IN (%(exp_type)s, %(chk_type)s, %(fcast_type)s)
              AND payload->>'experiment_id' = %(experiment_id)s
            ORDER BY ts ASC
            """,
            {
                "lookback_start": lookback_start,
                "as_of": effective_as_of,
                "exp_type": EXPOSURE_EVENT_TYPE,
                "chk_type": CHECKIN_EVENT_TYPE,
                "fcast_type": FORECAST_EVENT_TYPE,
                "experiment_id": experiment_id,
            },
        )
        audit_rows = _fetchall_dicts(
            cur, ("ts", "event_id", "agent_id", "session_id", "event_type", "payload")
        )

        exposures = [r for r in audit_rows if r["event_type"] == EXPOSURE_EVENT_TYPE]
        checkins = [r for r in audit_rows if r["event_type"] == CHECKIN_EVENT_TYPE]
        forecasts = [r for r in audit_rows if r["event_type"] == FORECAST_EVENT_TYPE]

        agent_ids = sorted(
            {str(r["agent_id"]).strip() for r in audit_rows if r.get("agent_id")}
        )
        session_ref_set: set[str] = {
            str(r["session_id"]).strip() for r in audit_rows if r.get("session_id")
        }
        for r in audit_rows:
            tref_val = _decode_json_dict(r.get("payload")).get("transport_session_ref")
            if isinstance(tref_val, str) and tref_val.strip():
                session_ref_set.add(tref_val.strip())
        session_refs = sorted(session_ref_set)
        transport_refs = sorted(
            s for s in session_refs if s.startswith(("xsid:", "mcpsid:"))
        )
        prediction_ids = sorted(
            {
                str(_decode_json_dict(r.get("payload")).get("prediction_id") or "").strip()
                for r in forecasts
                if _decode_json_dict(r.get("payload")).get("prediction_id")
            }
        )

        agents_by_id: dict[str, dict[str, Any]] = {}
        identities_by_agent: dict[str, dict[str, Any]] = {}
        outcomes: list[dict[str, Any]] = []
        tool_calls: list[dict[str, Any]] = []
        bindings: list[dict[str, Any]] = []

        if agent_ids:
            cur.execute(
                """
                SELECT id::text AS id, spawn_reason
                FROM core.agents
                WHERE id::text = ANY(%(agent_ids)s)
                """,
                {"agent_ids": agent_ids},
            )
            agents_by_id = {
                row["id"]: row for row in _fetchall_dicts(cur, ("id", "spawn_reason"))
            }

            cur.execute(
                """
                SELECT agent_id, metadata
                FROM core.identities
                WHERE agent_id = ANY(%(agent_ids)s)
                """,
                {"agent_ids": agent_ids},
            )
            identities_by_agent = {
                row["agent_id"]: row
                for row in _fetchall_dicts(cur, ("agent_id", "metadata"))
            }

        if agent_ids or session_refs:
            session_match_params = {
                "window_start": window_start,
                "as_of": effective_as_of,
                "has_agents": bool(agent_ids),
                "agent_ids": agent_ids or [""],
                "has_sessions": bool(session_refs),
                "session_refs": session_refs or [""],
                "has_transport_refs": bool(transport_refs),
                "transport_refs": transport_refs or [""],
                "mcp_domain_hex": _MCP_DOMAIN_HEX,
                "xsid_domain_hex": _XSID_DOMAIN_HEX,
            }
            cur.execute(
                """
                SELECT ts, agent_id, session_id, outcome_type, is_bad, detail
                FROM audit.outcome_events
                WHERE ts >= %(window_start)s
                  AND ts <= %(as_of)s
                  AND (
                        (%(has_agents)s AND agent_id = ANY(%(agent_ids)s))
                     OR (
                          %(has_sessions)s
                          AND session_id IS NOT NULL
                          AND (
                                session_id = ANY(%(session_refs)s)
                             OR (
                                  %(has_transport_refs)s
                                  AND (
                                        (
                                          session_id LIKE 'mcp:%%'
                                          AND ('mcpsid:' || left(encode(sha256(decode(%(mcp_domain_hex)s, 'hex') || convert_to(substr(session_id, 5), 'UTF8')), 'hex'), 24)) = ANY(%(transport_refs)s)
                                        )
                                     OR ('xsid:' || left(encode(sha256(decode(%(xsid_domain_hex)s, 'hex') || convert_to(session_id, 'UTF8')), 'hex'), 24)) = ANY(%(transport_refs)s)
                                  )
                                )
                          )
                        )
                  )
                ORDER BY ts ASC
                """,
                session_match_params,
            )
            outcomes = _fetchall_dicts(
                cur, ("ts", "agent_id", "session_id", "outcome_type", "is_bad", "detail")
            )

            cur.execute(
                """
                SELECT ts, agent_id, session_id, tool_name, success, payload
                FROM audit.tool_usage
                WHERE ts >= %(window_start)s
                  AND ts <= %(as_of)s
                  AND tool_name NOT LIKE 'lease.%%'
                  AND (
                        (%(has_agents)s AND agent_id = ANY(%(agent_ids)s))
                     OR (
                          %(has_sessions)s
                          AND session_id IS NOT NULL
                          AND (
                                session_id = ANY(%(session_refs)s)
                             OR (
                                  %(has_transport_refs)s
                                  AND (
                                        (
                                          session_id LIKE 'mcp:%%'
                                          AND ('mcpsid:' || left(encode(sha256(decode(%(mcp_domain_hex)s, 'hex') || convert_to(substr(session_id, 5), 'UTF8')), 'hex'), 24)) = ANY(%(transport_refs)s)
                                        )
                                     OR ('xsid:' || left(encode(sha256(decode(%(xsid_domain_hex)s, 'hex') || convert_to(session_id, 'UTF8')), 'hex'), 24)) = ANY(%(transport_refs)s)
                                  )
                                )
                          )
                        )
                  )
                ORDER BY ts ASC
                """,
                session_match_params,
            )
            tool_calls = _fetchall_dicts(
                cur, ("ts", "agent_id", "session_id", "tool_name", "success", "payload")
            )

        if prediction_ids:
            cur.execute(
                """
                SELECT agent_id, prediction_id, canonical_outcome_ts,
                       canonical_is_bad, canonical_detail
                FROM audit.outcome_prediction_bindings
                WHERE prediction_id = ANY(%(prediction_ids)s)
                """,
                {"prediction_ids": prediction_ids},
            )
            bindings = _fetchall_dicts(
                cur,
                (
                    "agent_id",
                    "prediction_id",
                    "canonical_outcome_ts",
                    "canonical_is_bad",
                    "canonical_detail",
                ),
            )

    return compute_checkin_experiment_report(
        experiment_id=experiment_id,
        window_start=window_start,
        window_end=window_end,
        as_of=effective_as_of,
        exposures=exposures,
        checkins=checkins,
        forecasts=forecasts,
        bindings=bindings,
        outcomes=outcomes,
        tool_calls=tool_calls,
        agents_by_id=agents_by_id,
        identities_by_agent=identities_by_agent,
    )


def connect():
    import psycopg2  # type: ignore

    dsn = os.environ.get(
        "GOVERNANCE_DATABASE_URL",
        "postgresql://postgres:postgres@localhost:5432/governance",
    )
    return psycopg2.connect(dsn)


def format_human_report(report: Mapping[str, Any]) -> str:
    """Render a readable multi-line summary with attrition first."""
    win = report["window"]
    att = report["attrition"]
    lines = [
        f"Check-in experiment report — {report['experiment_id']}",
        f"  window: [{win['since']}, {win['until']})  as_of: {win['as_of']}",
        (
            f"  attrition: {att['eligible_exposed_sessions']}/{att['total_linked_sessions_seen']} "
            f"eligible exposed sessions "
            f"(outside_window={att['outside_enrollment_window_sessions']}, "
            f"mixed_variant={att['mixed_variant_sessions_excluded']}, "
            f"unexposed_wording={att.get('unexposed_wording_sessions_excluded', 0)}, "
            f"non_adopter={att['non_adopter_sessions_excluded']})"
        ),
    ]
    reasons = att.get("wording_exclusions")
    if reasons and any(reasons.values()):
        lines.append(
            f"  no wording-delivery exposure row: {reasons['no_delivery_row_no_checkin']} without "
            f"an agent check-in, {reasons['no_delivery_row_with_checkin']} with one or more. "
            f"First delivery row after an agent check-in: {reasons['first_delivery_row_after_checkin']}."
        )
    variants = report.get("variants") or {}
    if not variants:
        lines.append("  variants: no eligible exposed sessions recorded in window")
        return "\n".join(lines)

    for vname, arm in variants.items():
        rep = arm["within_session_repeat"]
        dfc = arm["due_forecast_closure"]
        maa = arm["missed_actionable_advice"]
        grd = arm["grounded_records"]
        lines.append(f"  [{vname}] exposed={arm['exposed_sessions']} (zero_call={arm['zero_call_sessions']})")
        lines.append(
            f"    calls & repeat: {arm['sessions_with_checkin']}/{arm['exposed_sessions']} "
            f"called ({arm['checkin_session_rate']}); "
            f"repeat >=2: {rep['repeat_sessions']}/{rep['calling_sessions']} "
            f"conditional ({rep['conditional_repeat_rate']}), "
            f"unconditional ({rep['unconditional_repeat_rate']}); "
            f"n_calls={arm['agent_checkins_total']} (p50={arm['checkins_per_calling_session_p50']} among callers; "
            f"hook_excluded={arm['hook_checkins_excluded']})"
        )
        lines.append(
            f"    due forecasts: {dfc['evidence_backed_closed']}/{dfc['due_forecasts']} "
            f"evidence-backed ({dfc['evidence_backed_closure_rate']}); "
            f"self_graded={dfc['self_graded_or_unverified_closed']}, "
            f"unresolved={dfc['unresolved_due']}, not_yet_due={dfc['forecasts_not_yet_due']}"
        )
        lines.append(
            f"    missed advice: unsurfaced={maa['unsurfaced_actionable_advice']}/{maa['actionable_checkins']} "
            f"({maa['unsurfaced_advice_rate']}); "
            f"missed_interventions={maa['missed_interventions']}/{maa['sessions_with_actionable_advice']} "
            f"({maa['missed_intervention_rate']}); "
            f"unwarned_adverse={maa['unwarned_adverse_sessions']}/{arm['exposed_sessions']}"
        )
        lines.append(
            f"    grounded records: {grd['sessions_with_grounded_record']}/{arm['exposed_sessions']} "
            f"sessions ({grd['grounded_record_session_rate']}); "
            f"kg_writers={grd['sessions_with_kg_write']}/{arm['exposed_sessions']}"
        )
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--experiment-id", default=DEFAULT_EXPERIMENT_ID)
    parser.add_argument("--days", type=int, default=14)
    parser.add_argument("--since")
    parser.add_argument("--until")
    parser.add_argument("--as-of")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    try:
        if args.days <= 0:
            raise ValueError("days must be positive")
        if not args.experiment_id or not args.experiment_id.strip():
            raise ValueError("experiment_id must be non-empty")
        now = datetime.now(timezone.utc)
        until = normalize_utc_timestamp(args.until, name="until") if args.until else now
        since = (
            normalize_utc_timestamp(args.since, name="since")
            if args.since
            else until - timedelta(days=args.days)
        )
        as_of = (
            normalize_utc_timestamp(args.as_of, name="as_of")
            if args.as_of
            else max(until, now)
        )
        if since >= until:
            raise ValueError("since must be earlier than until")
        if as_of < until:
            raise ValueError("as_of must be at or after until")
    except ValueError as exc:
        parser.error(str(exc))
        return 2

    with connect() as conn:
        report = fetch_and_compute_report(
            conn,
            experiment_id=args.experiment_id.strip(),
            window_start=since,
            window_end=until,
            as_of=as_of,
        )

    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(format_human_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
