#!/usr/bin/env python3
"""Agent-adoption KPI snapshot over audit.tool_usage.

The adoption thesis (KG notes tagged agent-experience+adoption,
2026-06-12): governance calls today are hook-initiated; the conversion to
"value-sustained" use is measurable, not vibes. This script prints the four
numbers that baseline it:

  1. Check-in concentration — what share of process_agent_update calls come
     from the top-2 callers (residents). Baseline 2026-06-12: 76%.

     Every tool filter here means the DISPATCHED tool,
     COALESCE(payload->>'canonical_tool', tool_name), so workflow names
     (sync_state, record_result, store_finding, ...) count as the tools they
     reach. Changed 2026-09-13. The old name-only filters missed a fifth of
     check-ins and every outcome call, so expect a step-change UP at that
     date: it is the instrument being fixed, not usage rising. The name-only
     counts stay beside each changed figure for continuity. The exception is
     surface_return_rate, which uses invoked names on purpose, to tell an
     agent's workflow call from the same tool's polling traffic.
  2. Agent KG retrieval — knowledge/search_shared_memory calls from
     NAMED agents, excluding operator credentials (the dashboard). The legacy
     search_knowledge_graph alias is retained only where historical continuity
     across the rename requires it.
     Baseline: 3 per 14d, and both callers were burn-in probes.

     WAS "voluntary KG retrieval" and that name was the defect, not the
     query. "Voluntary" presupposes a baseline in which an agent would-or-
     would-not call absent context; no such baseline exists, because every
     call is conditioned on context the operator controls. So a zero here
     measures what was injected, NOT what agents valued, and reading it as
     indifference is a category error. (Renamed 2026-08-18, operator-
     identified. The lever model in the same KG notes already said
     "hook-initiated, value-sustained - NOT compliance-vs-voluntary"; this
     metric contradicted it.)

     What the number IS good for: retrieval volume, to size whether a
     ranking investment has anything to rank. What it CANNOT support: a
     claim about preference, adoption, or organic use.
  3. Onboard engagement (three honest cuts). `converted` means the agent made
     itself visible through either ceremonial process_agent_update OR the BEAM
     harness's external outcome signal. `ceremonial_converted` preserves the old
     process_agent_update-only cut. Reports: `converted`; adopter-cohort
     `cohort_engaged` (any value action — check-in / KG / outcome); and
     `did_nothing` (onboarded, made no UUID-attributed call = true bounce).
  4. Ground-truth pipe health — outcome_event success rate.
     Baseline: 17% (290/416 identity_error); fixed client-side 2026-06-12.

Usage:
    python3 scripts/dev/adoption_kpi.py [--days 14] [--json]
        [--experiment-id kg-adoption-pilot-v0-...]
        [--nudge-since 2026-08-17T00:00:00Z]
        [--nudge-until 2026-08-31T00:00:00Z]
        [--nudge-conversion-minutes 60]
"""
from __future__ import annotations

import argparse
import json
import re
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path


# This script is commonly invoked by path from the repository root. In that
# mode Python adds ``scripts/dev`` rather than the repository itself to
# ``sys.path``, so the resident-roster import below used to fail unless the
# operator remembered ``PYTHONPATH=.``. Keep standalone invocation honest.
_REPO_ROOT = str(Path(__file__).resolve().parent.parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)


_REVIEW_NUDGE_CONVERSION_MINUTES = 60


def _normalize_utc_bound(value, *, name: str):
    """Return an aware UTC datetime for a KPI observation bound."""
    if value is None:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"{name} must be an ISO-8601 timestamp") from exc
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError(f"{name} must include an explicit UTC offset")
    return value.astimezone(timezone.utc)


def connect():
    import psycopg2  # type: ignore

    dsn = os.environ.get(
        "GOVERNANCE_DATABASE_URL",
        "postgresql://postgres:postgres@localhost:5432/governance",
    )
    return psycopg2.connect(dsn)


# A gap this wide between two non-ceremony calls is the proxy for "the agent went
# and did other work, then came back". Governance cannot see non-governance
# work, so the gap is the only available stand-in — state it, do not hide it.
_RETURN_GAP_SECONDS = 60

# Callers whose governance calls are SCHEDULED or harness-wired: they call on a
# cadence, so "did it come back?" is answered by the cadence rather than by the
# caller. Excluded from the return-rate denominator for that reason alone.
#
# The word "elected" used to appear here and at the surface_return_rate query
# below, as the justification for excluding them. That is the volition word this
# module's own docstring declares a category error: every call is conditioned on
# context the operator controls, so no call is "elected" and none is not. The
# metric name was corrected on 2026-08-18; the presupposition survived one layer
# down, inside the filter, which is where it actually decided a number.
#
# Non-resident job/harness prefixes. Literal because they are job names this
# repo owns, not deployment configuration.
_SCHEDULED_JOB_PREFIXES = (
    "memory-kg-sync", "kg-gardener", "kg-sweep", "canary_", "Hermes Agent",
)


def _scheduled_label_re() -> str:
    """Regex for the scheduled cohort, resident half DERIVED from the roster.

    The resident names used to be hardcoded — the same six the fleet-identity
    guard's own FLEET_IDENTITIES list exists to keep out of shipped source. It
    never tripped CI because that guard's DEFAULT_PATHS covers src /
    governance_core / config / agents/sdk/src and not scripts/dev, so this was a
    correctness defect rather than a rule violation. The correctness part:
    a resident renamed, or added to UNITARES_RESIDENTS and not to the literal,
    silently entered the return-rate DENOMINATOR as an ordinary caller — and
    scheduled callers return by construction, so the drift INFLATED the measured
    return rate. It failed in the comfortable direction, quietly.

    Reading the roster means the two cannot disagree. On a residentless install
    (the default: UNITARES_RESIDENTS unset) this is the job prefixes alone,
    which is correct — there are no residents to exclude.
    """
    from src.grounding.class_indicator import load_resident_labels

    parts = [re.escape(label) for label in sorted(load_resident_labels())]
    parts += [re.escape(prefix) for prefix in _SCHEDULED_JOB_PREFIXES]
    return "^(" + "|".join(parts) + ")"


def _snapshot_queries() -> dict:
    return {
        # DISPATCHED tool, not the name typed. `tool_name` records what the
        # caller invoked, so a `sync_state` check-in (the workflow name the SDK
        # and adapters use) is a `process_agent_update` call that a
        # `tool_name = 'process_agent_update'` filter never sees: 1,696 of
        # 8,050 check-ins over the 14d before 2026-09-13. The recorder writes
        # payload.canonical_tool on every aliased row since #1424
        # (2026-07-31, the same instant the MCP transports began recording at
        # all), so COALESCE(payload->>'canonical_tool', tool_name) is the
        # dispatched tool for every row in the instrumented era.
        # `invoked_name_total` keeps the old name-only count for continuity.
        # Concentration is the one figure here with a recorded baseline that
        # moves: top-2 share read 75.3% name-only and 59.5% dispatched over
        # the same 14d window, because the top-2 callers check in as
        # process_agent_update and the sync_state callers are spread out. The
        # 76% baseline above was taken name-only.
        "checkin_concentration": """
            WITH calls AS (
                SELECT agent_id, count(*) n
                FROM audit.tool_usage
                WHERE ts > now() - make_interval(days => %(days)s)
                  AND coalesce(payload->>'canonical_tool', tool_name) = 'process_agent_update'
                  AND success
                GROUP BY 1
            )
            SELECT coalesce(sum(n), 0) AS total,
                   coalesce((SELECT sum(n) FROM (
                       SELECT n FROM calls ORDER BY n DESC LIMIT 2) top2), 0) AS top2,
                   (SELECT count(*) FROM audit.tool_usage
                     WHERE ts > now() - make_interval(days => %(days)s)
                       AND tool_name = 'process_agent_update' AND success
                   ) AS invoked_name_total
            FROM calls
        """,
        "agent_kg_retrieval": """
            -- Named agents only; operator credentials (the dashboard) are
            -- operator retrieval, not agent-initiated retrieval.
            --
            -- RETRIEVAL means action IN ('search','details'). Corrected
            -- 2026-08-18: the query counted EVERY `knowledge` action, so KG
            -- housekeeping landed in a number labelled retrieval — over one
            -- 14d window that was 1,704 `audit` + 562 `cleanup` + 367
            -- `update`/`store` from the resident sweep against 225 real
            -- queries. Expect a step-change DOWN in the checkpoint log at
            -- this date; it is the metric being fixed, not usage falling.
            -- `all_action_calls` keeps the old broad count for continuity.
            --
            -- Tool list also corrected: `search_knowledge_graph` (a registered
            -- tool) had 0 rows in 30d; the workflow name `search_shared_memory`
            -- dispatches to `knowledge`, which the dispatched-tool filter covers.
            SELECT count(*) FILTER (WHERE u.payload->>'action' IN ('search', 'details'))
                       AS named_searches,
                   count(DISTINCT u.agent_id) FILTER (WHERE u.payload->>'action' IN ('search', 'details'))
                       AS distinct_agents,
                   count(*) AS all_action_calls,
                   count(*) FILTER (WHERE u.payload->>'action' IN ('search', 'details')
                                      AND a.label ~* %(scheduled_re)s)
                       AS scheduled_searches
            FROM audit.tool_usage u
            LEFT JOIN core.agents a ON a.id::text = u.agent_id
            WHERE u.ts > now() - make_interval(days => %(days)s)
              AND coalesce(u.payload->>'canonical_tool', u.tool_name) = 'knowledge'
              AND u.agent_id IS NOT NULL
              AND coalesce(a.label, '') NOT LIKE 'operator\\_%%'
              AND coalesce(a.label, '') NOT LIKE 'canary\\_%%'
        """,
        # Continuation, not counts. An operator prompt can license call 1
        # ("use the tools on your own accord"); it does not license call 2.
        #
        # Named for what is OBSERVED, not for why. This metric shipped hours
        # earlier as `elective_continuation`, which breaks this repo's own rule
        # that a metric name must not presuppose agent volition — "elective"
        # asserts a choice the data cannot show. The observation is narrower and
        # survives: a second call to the same surface followed a first one,
        # after a gap. Whether that was chosen is not in the row.
        # So the adoption question that survives not knowing the prompt is:
        # after a first non-ceremony call, did another follow to that
        # surface later, after a gap wide enough to mean it did other work?
        #
        # Matches the lever model's own inertia finding (call 1 predicts
        # calls 2..n) — the CONDITIONAL rate is what a payload lever should
        # move; raw volume never was.
        #
        # Non-ceremony excludes: lifecycle ceremony (hook-emitted), the polling
        # surfaces (get_governance_metrics ~991k/14d, list_agents = the
        # Discord bridge), lease substrate, KG housekeeping, dialectic
        # dashboard reads, and the scheduled cohort (residents, KG jobs,
        # canaries, and the hermes harness loop, which calls record_result on a
        # cadence — so its return is set by the schedule, not by the caller).
        # Keyed on the INVOKED name on purpose, unlike every other query here:
        # the workflow names (check_working_state, store_finding) mark an
        # agent's own call, while their dispatched tools
        # (get_governance_metrics, knowledge) also carry polling and
        # housekeeping traffic this metric excludes.
        "surface_return_rate": """
            WITH eligible_calls AS (
                SELECT u.ts, u.agent_id,
                       a.label ~* %(scheduled_re)s AS scheduled,
                       CASE WHEN u.tool_name IN ('knowledge', 'search_shared_memory')
                                THEN 'kg'
                            WHEN u.tool_name IN ('dialectic', 'request_review')
                                THEN 'dialectic'
                            ELSE 'other' END AS surface
                FROM audit.tool_usage u
                JOIN core.agents a ON a.id::text = u.agent_id
                WHERE u.ts > now() - make_interval(days => %(days)s)
                  AND (
                        (u.tool_name IN ('knowledge', 'search_shared_memory')
                         AND u.payload->>'action' IN ('search', 'details'))
                     OR (u.tool_name IN ('dialectic', 'request_review')
                         AND coalesce(u.payload->>'action', 'request')
                             NOT IN ('get', 'list'))
                     OR u.tool_name IN ('observe', 'check_working_state',
                                        'self_recovery', 'store_finding',
                                        'leave_note', 'export', 'calibration')
                  )
            ),
            non_ceremony AS (
                SELECT ts, agent_id, surface
                FROM eligible_calls
                WHERE NOT scheduled
            ),
            gaps AS (
                SELECT *, lag(ts) OVER (PARTITION BY agent_id ORDER BY ts) AS prev_any,
                          lag(ts) OVER (PARTITION BY agent_id, surface ORDER BY ts) AS prev_surface
                FROM non_ceremony
            ),
            per_agent AS (
                SELECT agent_id,
                       count(*) AS calls,
                       max(EXTRACT(epoch FROM ts) - EXTRACT(epoch FROM prev_any)) AS max_gap_s,
                       count(*) FILTER (WHERE surface = 'kg') AS kg_calls,
                       max(EXTRACT(epoch FROM ts) - EXTRACT(epoch FROM prev_surface))
                           FILTER (WHERE surface = 'kg') AS kg_gap_s
                FROM gaps GROUP BY 1
            )
            SELECT count(*) AS agents_with_calls,
                   sum(calls) AS surface_calls,
                   count(*) FILTER (WHERE max_gap_s >= %(return_gap_s)s) AS agents_returned,
                   count(*) FILTER (WHERE kg_calls > 0) AS kg_agents,
                   count(*) FILTER (WHERE kg_gap_s >= %(return_gap_s)s) AS kg_returned,
                   -- How many agents this metric DELETED from its own
                   -- denominator. The same regex is used two metrics up to
                   -- DISCLOSE composition ("N of them scheduled"); here it was
                   -- a silent exclusion, and the printed line reported no
                   -- excluded count at all. A reader could not tell whether the
                   -- rate covered the fleet or a filtered slice of it.
                   (SELECT count(DISTINCT agent_id)
                      FROM eligible_calls
                     WHERE scheduled) AS scheduled_excluded
            FROM per_agent
        """,
        # Onboard engagement. `converted` used to mean process_agent_update only,
        # which made BEAM-dispatch harness identities look like permanent
        # non-converters even though they emit externally verified outcome_event
        # rows under their governance UUID (#1055). Keep the ceremonial-only cut
        # as a separate continuity field, and make the headline conversion count
        # the real BEAM check-in surface too. dispatch_beam runs one harness per
        # backend bot, each onboarding under its own spawn_reason (claude keeps
        # the original `dispatch_beam_harness`); all of them are harnesses, not
        # adopters.
        "onboard_conversion": """
            WITH a AS (
                SELECT a.id,
                       (a.spawn_reason IS NULL OR a.spawn_reason NOT IN (
                           'dispatch_beam_harness','dispatch_beam_harness_wiring_test',
                           'dispatch_beam_codex_harness','dispatch_beam_agy_harness',
                           'operator_credential','dialectic_reviewer','burnin_probe',
                           'perf_profile_load','scheduled_kg_audit','orchestrated_thread_anchor',
                           'auto_onboard_no_session','compaction','rename_from_anon')
                       ) AS is_adopter
                FROM core.agents a
                WHERE a.created_at > now() - make_interval(days => %(days)s)
                  -- Scheduled positive-control probes (dialectic_canary.py,
                  -- #1387 gate amendment) are synthetic traffic: exclude them
                  -- from every cohort cut, not just the adopter flag — a
                  -- daily probe would otherwise read as a daily mint+engage.
                  AND coalesce(a.label, '') NOT LIKE 'canary\\_%%'
            ),
            f AS (
                SELECT a.id, a.is_adopter,
                    -- Dispatched tool (see checkin_concentration): a
                    -- sync_state check-in is this ceremony too.
                    EXISTS (SELECT 1 FROM audit.tool_usage t WHERE t.agent_id = a.id::text
                            AND t.success
                            AND coalesce(t.payload->>'canonical_tool', t.tool_name) = 'process_agent_update'
                    ) AS ceremonial_checked_in,
                    EXISTS (SELECT 1 FROM audit.tool_usage t WHERE t.agent_id = a.id::text
                            AND t.success AND t.tool_name = 'process_agent_update'
                    ) AS ceremonial_checked_in_invoked_name,
                    EXISTS (SELECT 1 FROM audit.outcome_events oe WHERE oe.agent_id = a.id::text
                            AND oe.ts > now() - make_interval(days => %(days)s)
                            AND oe.verification_source = 'external_signal'
                            AND oe.detail->>'harness' = 'beam') AS beam_checked_in,
                    (
                        -- Matched on the DISPATCHED tool (see
                        -- checkin_concentration). `knowledge` covers the
                        -- workflow names that reach it (search_shared_memory,
                        -- store_finding, update_finding), `process_agent_update`
                        -- covers sync_state, and `outcome_event` covers
                        -- record_result. The name-only predicate listed
                        -- search_shared_memory after a 2026-08 correction but
                        -- still missed sync_state and the two write names, so
                        -- an agent whose only value action was one of them read
                        -- as not engaged. `search_knowledge_graph` is a
                        -- registered tool with no recent traffic, kept so the
                        -- metric stays comparable.
                        EXISTS (SELECT 1 FROM audit.tool_usage t WHERE t.agent_id = a.id::text AND t.success
                                AND coalesce(t.payload->>'canonical_tool', t.tool_name) IN (
                                    'process_agent_update','knowledge',
                                    'search_knowledge_graph','outcome_event'))
                        OR EXISTS (SELECT 1 FROM audit.outcome_events oe WHERE oe.agent_id = a.id::text
                                   AND oe.ts > now() - make_interval(days => %(days)s))
                    ) AS engaged_value,
                    (
                        -- lease.* rows are lease-plane events forwarded into
                        -- audit.tool_usage by the BEAM outbox forwarder;
                        -- nearly all are holder_class=process_instance
                        -- presence heartbeats from ordinary session
                        -- onboarding — substrate emission, not agent action.
                        -- Without the exclusion a heartbeat-only agent read
                        -- as having done something, understating true bounce.
                        -- (A bare percent sign in this comment would read as
                        -- a placeholder to psycopg2, hence the wording.)
                        EXISTS (SELECT 1 FROM audit.tool_usage t WHERE t.agent_id = a.id::text
                                AND t.tool_name NOT LIKE 'lease.%%')
                        OR EXISTS (SELECT 1 FROM audit.outcome_events oe WHERE oe.agent_id = a.id::text
                                   AND oe.ts > now() - make_interval(days => %(days)s))
                    ) AS did_anything
                FROM a
            )
            SELECT count(*) AS minted,
                   count(*) FILTER (WHERE ceremonial_checked_in OR beam_checked_in) AS converted,
                   count(*) FILTER (WHERE ceremonial_checked_in) AS ceremonial_converted,
                   count(*) FILTER (WHERE ceremonial_checked_in_invoked_name)
                       AS ceremonial_converted_invoked_name,
                   count(*) FILTER (WHERE beam_checked_in) AS beam_converted,
                   count(*) FILTER (WHERE is_adopter) AS cohort_minted,
                   count(*) FILTER (WHERE is_adopter AND engaged_value) AS cohort_engaged,
                   count(*) FILTER (WHERE NOT did_anything) AS did_nothing
            FROM f
        """,
        # Dispatched tool (see checkin_concentration). Outcomes arrive as
        # `record_result`, the workflow name: over the 14d before 2026-09-13
        # every one of 370 outcome calls did, so the name-only filter read
        # ZERO rows. That zero was the instrument, blind to the name callers
        # use, not an idle pipe. `invoked_name_total` keeps the old count.
        "outcome_pipe_health": """
            SELECT count(*) AS total,
                   count(*) FILTER (WHERE success) AS ok,
                   count(*) FILTER (WHERE error_type = 'identity_error') AS identity_errors,
                   count(*) FILTER (WHERE tool_name = 'outcome_event') AS invoked_name_total
            FROM audit.tool_usage
            WHERE ts > now() - make_interval(days => %(days)s)
              AND coalesce(payload->>'canonical_tool', tool_name) = 'outcome_event'
        """,
        "proactive_kg_surface": """
            -- Legacy KG candidate telemetry. These events are emitted only
            -- inside an explicit include_memory_suggestions path, so they are
            -- not unsolicited alerts. The historical payload.surfaced bit is
            -- response-mode-derived even though KG discoveries pass through
            -- every response shape; it cannot establish final delivery.
            SELECT count(*) AS fired,
                   count(DISTINCT agent_id) AS agents
            FROM audit.events
            WHERE ts > now() - make_interval(days => %(days)s)
              AND event_type = 'mirror_signal.emit'
              AND payload->'signals' @> '[{"signal_type": "kg_proactive_surface"}]'
        """,
        "review_nudge": """
            -- In-flow review nudge (adoption increment 2, #1685): emitted inside
            -- mirror_signal.emit events as a review_nudge trigger. Same
            -- surfaced-vs-shadow semantics as the proactive KG surface, except
            -- the nudge also reaches non-mirror modes via next_action, so
            -- `fired` is the population that saw it.
            SELECT count(*) AS fired,
                   count(DISTINCT agent_id) AS agents,
                   count(DISTINCT (agent_id, session_id))
                       FILTER (WHERE session_id IS NOT NULL) AS sessions,
                   count(*) FILTER (WHERE session_id IS NULL) AS unattributed_events
            FROM audit.events
            WHERE ts >= %(nudge_since)s
              AND ts < %(nudge_until)s
              AND event_type = 'mirror_signal.emit'
              AND payload->'signals' @> '[{"signal_type": "review_nudge"}]'
        """,
        "review_nudge_conversion": """
            -- Nudge -> review conversion: a successful request action from the
            -- same agent AND resolved caller session, within the pre-registered
            -- post-nudge horizon. This deliberately reads audit.tool_usage,
            -- where request actions and caller sessions are explicit, rather
            -- than attributing any later dialectic_sessions row to the nudge.
            WITH nudges AS (
                SELECT agent_id, session_id, min(ts) AS first_nudge
                FROM audit.events
                WHERE ts >= %(nudge_since)s
                  AND ts < %(nudge_until)s
                  AND event_type = 'mirror_signal.emit'
                  AND payload->'signals' @> '[{"signal_type": "review_nudge"}]'
                  AND agent_id IS NOT NULL
                  AND session_id IS NOT NULL
                GROUP BY agent_id, session_id
            ), conversions AS (
                SELECT n.agent_id, n.session_id, min(u.ts) AS converted_at
                FROM nudges n
                JOIN audit.tool_usage u
                  ON u.agent_id = n.agent_id
                 AND u.session_id = n.session_id
                 AND u.ts >= n.first_nudge
                 AND u.ts < LEAST(
                     n.first_nudge + make_interval(
                         mins => %(nudge_conversion_minutes)s
                     ),
                     %(nudge_until)s
                 )
                 AND coalesce(u.payload->>'canonical_tool', u.tool_name) = 'dialectic'
                 AND u.payload->>'action' = 'request'
                 AND u.success
                GROUP BY n.agent_id, n.session_id
            )
            SELECT count(*) AS eligible_sessions,
                   count(c.converted_at) AS converted_sessions,
                   count(DISTINCT n.agent_id) AS eligible_agents,
                   count(DISTINCT c.agent_id) AS converted_agents
            FROM nudges n
            LEFT JOIN conversions c
              ON c.agent_id = n.agent_id
             AND c.session_id = n.session_id
        """,
    }


def _experiment_queries() -> dict[str, str]:
    """Queries for one preregistered agent-adoption experiment.

    Generic ``audit.events`` is intentional. Experiment scores must not enter
    ``audit.outcome_events`` because that table feeds governance calibration.
    The experiment id is always an explicit equality filter: separate pilots
    are never silently pooled.
    """
    return {
        "run_receipts": """
            SELECT count(*) AS run_receipts,
                   coalesce(sum((payload->>'expected_steps')::int), 0)
                       AS expected_steps,
                   count(*) FILTER (
                       WHERE coalesce((payload->>'preflight_passed')::boolean, false)
                   ) AS preflight_passed_runs,
                   count(*) FILTER (
                       WHERE coalesce((payload->>'recording_canary_passed')::boolean, false)
                   ) AS recording_canary_passed_runs
            FROM audit.events
            WHERE ts > now() - make_interval(days => %(days)s)
              AND event_type = 'agent_adoption.run.v1'
              AND payload->>'experiment_id' = %(experiment_id)s
        """,
        "cell_funnel": """
            SELECT coalesce(payload->>'arm', 'unknown') AS arm,
                   coalesce(payload->>'backend', 'none') AS backend,
                   count(*) AS observed_steps,
                   count(*) FILTER (WHERE coalesce((payload->>'eligible')::boolean, false))
                       AS eligible_steps,
                   count(*) FILTER (WHERE coalesce((payload->>'catalog_exposed')::boolean, false))
                       AS catalog_exposed,
                   count(*) FILTER (WHERE coalesce((payload->>'contextual_surface')::boolean, false))
                       AS contextual_surface,
                   count(*) FILTER (WHERE coalesce((payload->>'reminder_withdrawn')::boolean, false))
                       AS reminder_withdrawn,
                   count(*) FILTER (WHERE coalesce((payload->>'result_injected')::boolean, false))
                       AS result_injected,
                   count(*) FILTER (WHERE coalesce((payload->>'backend_reachable')::boolean, false))
                       AS backend_reachable,
                   count(*) FILTER (WHERE coalesce((payload->>'step_receipt_recorded')::boolean, false))
                       AS step_receipt_recorded,
                   count(*) FILTER (
                       WHERE jsonb_array_length(coalesce(payload->'material_source_ids', '[]'::jsonb)) > 0
                   ) AS material_source_use,
                   count(*) FILTER (WHERE payload ? 'objective_quality')
                       AS objective_outcomes_scored,
                   count(*) FILTER (WHERE coalesce((payload->>'failed')::boolean, false))
                       AS failures,
                   count(*) FILTER (WHERE coalesce((payload->>'operator_intervention')::boolean, false))
                       AS operator_interventions,
                   avg((payload->>'objective_quality')::double precision)
                       FILTER (WHERE payload ? 'objective_quality') AS mean_objective_quality,
                   avg((payload->>'latency_ms')::double precision)
                       FILTER (WHERE payload ? 'latency_ms') AS mean_latency_ms,
                   avg((payload->>'tokens')::double precision)
                       FILTER (WHERE payload ? 'tokens') AS mean_tokens,
                   avg((payload->>'net_utility')::double precision)
                       FILTER (WHERE payload ? 'net_utility') AS mean_net_utility,
                   count(*) FILTER (
                       WHERE coalesce((payload->>'post_withdrawal_retrieval')::boolean, false)
                   ) AS post_withdrawal_retrieval
            FROM audit.events
            WHERE ts > now() - make_interval(days => %(days)s)
              AND event_type = 'agent_adoption.step.v1'
              AND payload->>'experiment_id' = %(experiment_id)s
            GROUP BY 1, 2
            ORDER BY 1, 2
        """,
    }


def snapshot(
    days: int,
    *,
    experiment_id: str | None = None,
    checkin_experiment_id: str | None = None,
    nudge_since=None,
    nudge_until=None,
    nudge_conversion_minutes: int = _REVIEW_NUDGE_CONVERSION_MINUTES,
) -> dict:
    if days <= 0:
        raise ValueError("days must be positive")
    if experiment_id is not None and not experiment_id.strip():
        raise ValueError("experiment_id must be non-empty when supplied")
    if checkin_experiment_id is not None and not checkin_experiment_id.strip():
        raise ValueError("checkin_experiment_id must be non-empty when supplied")
    if nudge_conversion_minutes <= 0:
        raise ValueError("nudge_conversion_minutes must be positive")

    # Keep argument validation usable in lean/report-only environments where
    # the optional PostgreSQL driver is intentionally absent.  A valid
    # snapshot request still imports the driver immediately before DB use.
    import psycopg2.extras  # type: ignore

    window_end = _normalize_utc_bound(nudge_until, name="nudge_until")
    if window_end is None:
        window_end = datetime.now(timezone.utc)
    window_start = _normalize_utc_bound(nudge_since, name="nudge_since")
    if window_start is None:
        window_start = window_end - timedelta(days=days)
    if window_start >= window_end:
        raise ValueError("nudge_since must be earlier than nudge_until")

    queries = _snapshot_queries()
    query_params = {
        "days": days,
        # Scheduled/wired callers: residents on timers, KG maintenance jobs,
        # dialectic canaries, and the hermes harness loop. Not elections.
        "scheduled_re": _scheduled_label_re(),
        "return_gap_s": _RETURN_GAP_SECONDS,
        "nudge_since": window_start,
        "nudge_until": window_end,
        "nudge_conversion_minutes": nudge_conversion_minutes,
        "experiment_id": experiment_id,
    }
    out: dict = {
        "window_days": days,
        "review_nudge_window": {
            "since": window_start.isoformat(),
            "until": window_end.isoformat(),
            "conversion_minutes": nudge_conversion_minutes,
        },
    }
    with connect() as conn:
        with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
            for key, sql in queries.items():
                cur.execute(sql, query_params)
                out[key] = dict(cur.fetchone())
            if experiment_id is not None:
                experiment_queries = _experiment_queries()
                cur.execute(experiment_queries["run_receipts"], query_params)
                run_receipts = dict(cur.fetchone())
                cur.execute(experiment_queries["cell_funnel"], query_params)
                cells = [dict(row) for row in cur.fetchall()]
                observed_steps = sum(int(row["observed_steps"]) for row in cells)
                expected_steps = int(run_receipts["expected_steps"])
                out["agent_adoption_experiment"] = {
                    "experiment_id": experiment_id,
                    "run_receipts": run_receipts,
                    "observed_steps": observed_steps,
                    "expected_steps": expected_steps,
                    "receipt_gap": max(expected_steps - observed_steps, 0),
                    "cells": cells,
                }
            if checkin_experiment_id is not None:
                from scripts.dev.checkin_experiment_metrics import fetch_and_compute_report

                out["checkin_experiment"] = fetch_and_compute_report(
                    conn,
                    experiment_id=checkin_experiment_id.strip(),
                    window_start=window_start,
                    window_end=window_end,
                    as_of=max(window_end, datetime.now(timezone.utc)),
                )
    cc = out["checkin_concentration"]
    cc["top2_share_pct"] = round(100 * cc["top2"] / cc["total"], 1) if cc["total"] else None
    ec = out["surface_return_rate"]
    ec["returned_pct"] = (
        round(100 * ec["agents_returned"] / ec["agents_with_calls"], 1)
        if ec["agents_with_calls"] else None
    )
    ec["kg_returned_pct"] = (
        round(100 * ec["kg_returned"] / ec["kg_agents"], 1) if ec["kg_agents"] else None
    )
    oc = out["onboard_conversion"]
    oc["conversion_pct"] = round(100 * oc["converted"] / oc["minted"], 1) if oc["minted"] else None
    oc["ceremonial_conversion_pct"] = (
        round(100 * oc["ceremonial_converted"] / oc["minted"], 1) if oc["minted"] else None
    )
    oc["beam_conversion_pct"] = (
        round(100 * oc["beam_converted"] / oc["minted"], 1) if oc["minted"] else None
    )
    oc["cohort_engaged_pct"] = round(100 * oc["cohort_engaged"] / oc["cohort_minted"], 1) if oc["cohort_minted"] else None
    oc["did_nothing_pct"] = round(100 * oc["did_nothing"] / oc["minted"], 1) if oc["minted"] else None
    op = out["outcome_pipe_health"]
    op["success_pct"] = round(100 * op["ok"] / op["total"], 1) if op["total"] else None
    rc = out["review_nudge_conversion"]
    rc["conversion_pct"] = (
        round(100 * rc["converted_sessions"] / rc["eligible_sessions"], 1)
        if rc["eligible_sessions"] else None
    )

    # Recall-miss telemetry (#972): a zero-result / low-confidence search is a
    # no-value interaction — an adoption signal, so it belongs in this snapshot.
    # File-based, written by the live search path; summarize() reads it relative
    # to whatever checkout runs (the daily cron runs from the deploy worktree →
    # the live telemetry file). Fail-open: telemetry must never break the KPI.
    try:
        import sys as _sys
        from pathlib import Path as _Path
        _root = str(_Path(__file__).resolve().parent.parent.parent)
        if _root not in _sys.path:
            _sys.path.insert(0, _root)
        from src.recall_telemetry import summarize as _recall_summarize
        out["recall_misses"] = _recall_summarize()
    except Exception as exc:  # noqa: BLE001
        out["recall_misses"] = {"error": str(exc)}
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--days", type=int, default=14)
    parser.add_argument(
        "--experiment-id",
        help=(
            "Report the step-separated funnel for exactly one "
            "agent_adoption.run.v1/step.v1 experiment id"
        ),
    )
    parser.add_argument(
        "--checkin-experiment-id",
        help=(
            "Report live-session check-in variant metrics (#3460 item 5) "
            "for one checkin_experiment.*.v1 experiment id"
        ),
    )
    parser.add_argument("--nudge-since")
    parser.add_argument("--nudge-until")
    parser.add_argument(
        "--nudge-conversion-minutes",
        type=int,
        default=_REVIEW_NUDGE_CONVERSION_MINUTES,
    )
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()

    try:
        snap = snapshot(
            args.days,
            experiment_id=args.experiment_id,
            checkin_experiment_id=args.checkin_experiment_id,
            nudge_since=args.nudge_since,
            nudge_until=args.nudge_until,
            nudge_conversion_minutes=args.nudge_conversion_minutes,
        )
    except ValueError as exc:
        parser.error(str(exc))
    if args.json:
        print(json.dumps(snap, indent=2, default=str))
        return 0

    cc, kg = snap["checkin_concentration"], snap["agent_kg_retrieval"]
    oc, op = snap["onboard_conversion"], snap["outcome_pipe_health"]
    print(f"Adoption KPI snapshot — last {args.days}d")
    print(f"  check-ins: {cc['total']} total, top-2 callers {cc['top2_share_pct']}% "
          f"(dispatched; {cc['invoked_name_total']} invoked as process_agent_update)")
    print(f"  agent KG retrieval (named agents): {kg['named_searches']} search/details calls "
          f"by {kg['distinct_agents']} agents "
          f"({kg['scheduled_searches']} of them scheduled; "
          f"{kg['all_action_calls']} knowledge calls of ALL actions)")
    ec = snap["surface_return_rate"]
    print(f"  surface return rate: {ec['agents_returned']}/{ec['agents_with_calls']} agents "
          f"({ec['returned_pct']}%) came back to a governance surface after a "
          f"{_RETURN_GAP_SECONDS}s+ gap — {ec['surface_calls']} non-ceremony calls")
    print(f"    (excludes {ec.get('scheduled_excluded', 0)} scheduled/harness-wired "
          f"callers, whose return is set by their cadence)")
    print(f"    KG surface alone: {ec['kg_returned']}/{ec['kg_agents']} "
          f"({ec['kg_returned_pct']}%) searched again later")
    print(f"  onboard→checkin (process + BEAM external): {oc['converted']}/{oc['minted']} "
          f"({oc['conversion_pct']}%)")
    print(f"    ceremonial-only: {oc['ceremonial_converted']}/{oc['minted']} "
          f"[{oc['ceremonial_converted_invoked_name']} by name process_agent_update] "
          f"({oc['ceremonial_conversion_pct']}%); "
          f"BEAM external: {oc['beam_converted']}/{oc['minted']} "
          f"({oc['beam_conversion_pct']}%)")
    print(f"  adopter value-engagement: {oc['cohort_engaged']}/{oc['cohort_minted']} "
          f"({oc['cohort_engaged_pct']}%) — real-agent cohort, ANY value action (check-in/KG/outcome)")
    print(f"  true bounce (onboarded, did nothing): {oc['did_nothing']}/{oc['minted']} "
          f"({oc['did_nothing_pct']}%)")
    print(f"  outcome_event pipe: {op['success_pct']}% success "
          f"({op['identity_errors']} identity_errors of {op['total']}; "
          f"{op['invoked_name_total']} invoked as outcome_event)")
    pk = snap["proactive_kg_surface"]
    print(f"  legacy KG candidate events: {pk['fired']} emitted by "
          f"{pk['agents']} agents; final delivery unknown")
    rn = snap["review_nudge"]
    rc = snap["review_nudge_conversion"]
    rw = snap["review_nudge_window"]
    print(f"  review nudge (#1685): {rn['fired']} fired for {rn['agents']} agents "
          f"across {rn['sessions']} attributable sessions; "
          f"{rn['unattributed_events']} events lacked session attribution")
    print(f"    same-session request within {rw['conversion_minutes']}m: "
          f"{rc['converted_sessions']}/{rc['eligible_sessions']} "
          f"({rc['conversion_pct']}%); window [{rw['since']}, {rw['until']})")
    rm = snap.get("recall_misses") or {}
    print(f"  recall misses (search no-value, #972): {rm.get('total', 0)} total "
          f"{rm.get('by_class', {})}")
    experiment = snap.get("agent_adoption_experiment")
    if experiment:
        print(f"  adoption experiment {experiment['experiment_id']}: "
              f"{experiment['observed_steps']}/{experiment['expected_steps']} "
              f"step receipts ({experiment['receipt_gap']} missing)")
        for cell in experiment["cells"]:
            print(
                "    "
                f"{cell['arm']}/{cell['backend']}: "
                f"{cell['observed_steps']} observed, "
                f"{cell['material_source_use']} material-use, "
                f"{cell['objective_outcomes_scored']} scored, "
                f"{cell['failures']} failures"
            )
    checkin_exp = snap.get("checkin_experiment")
    if checkin_exp:
        from scripts.dev.checkin_experiment_metrics import format_human_report

        print("  " + format_human_report(checkin_exp).replace("\n", "\n  "))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
