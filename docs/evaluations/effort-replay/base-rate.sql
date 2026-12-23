-- Base rate for the effort-replay fixture (tests/effort_replay/incidents-v0.json).
-- Read-only. Unit: one agent in one clock hour with at least 3 check-ins.
-- "Outside result" means an outcome row whose verification_source is
-- 'external_signal'. Edit the two bounds to re-measure another window.
SET default_transaction_read_only = on;

WITH checkins AS (
    SELECT agent_id, date_trunc('hour', ts) AS hour, count(*) AS n
    FROM audit.events
    WHERE event_type = 'checkin_experiment.checkin.v1'
      AND ts >= '2026-11-23+00' AND ts < '2026-12-23+00'
    GROUP BY 1, 2
), outside AS (
    SELECT agent_id, date_trunc('hour', ts) AS hour, count(*) AS n
    FROM audit.outcome_events
    WHERE verification_source = 'external_signal'
      AND ts >= '2026-11-23+00' AND ts < '2026-12-23+00'
    GROUP BY 1, 2
)
SELECT
    count(*) FILTER (WHERE c.n >= 3)                    AS busy_agent_hours,
    count(*) FILTER (WHERE c.n >= 3 AND o.n IS NULL)    AS busy_without_outside_result,
    count(DISTINCT c.agent_id) FILTER (WHERE c.n >= 3)  AS agents
FROM checkins c
LEFT JOIN outside o USING (agent_id, hour);
