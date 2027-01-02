-- P3 idempotent checkpoint assessment & fenced lease-expired delivery reclaim.
-- Links assessed EISV state rows to core.checkpoints (at most one per
-- checkpoint), enforces one advertised tactical prediction per checkpoint
-- (and at most one evidence_row per (checkpoint_id, evidence_row_index)), and
-- adds monotonic attempt_generation fencing + lease_expires_at to
-- assessment.checkpoint_deliveries so expired 'started' deliveries can be
-- safely reclaimed without double-applying ODE/EMA or duplicating rows.
BEGIN;

ALTER TABLE core.checkpoints
    ADD COLUMN IF NOT EXISTS retry_safe BOOLEAN NOT NULL DEFAULT FALSE;

COMMENT ON COLUMN core.checkpoints.retry_safe IS
    'TRUE when a post-095 caller supplied an explicit idempotency_key (reclaimable by keyed retry); FALSE for keyless check-ins and pre-095 rows without recorded key provenance (eligible for abandonment retirement after lease expiry).';

ALTER TABLE core.agent_state
    ADD COLUMN IF NOT EXISTS checkpoint_id UUID;

DO $$ BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'core.agent_state'::regclass
          AND conname = 'agent_state_checkpoint_id_fkey'
    ) THEN
        ALTER TABLE core.agent_state
            ADD CONSTRAINT agent_state_checkpoint_id_fkey
            FOREIGN KEY (checkpoint_id) REFERENCES core.checkpoints(checkpoint_id)
            ON DELETE SET NULL;
    END IF;
END $$;

CREATE UNIQUE INDEX IF NOT EXISTS uq_agent_state_checkpoint_id
    ON core.agent_state (checkpoint_id)
    WHERE checkpoint_id IS NOT NULL;

-- Safely detach checkpoint_id on any hypothetical pre-095 duplicate rows
-- (preserving consumed rows first, then earliest created_at) so unique index
-- creation never fails on existing data without deleting any prediction row.
WITH ranked_advertised AS (
    SELECT prediction_id,
           ROW_NUMBER() OVER (
               PARTITION BY checkpoint_id
               ORDER BY (consumed_at IS NOT NULL) DESC, created_at ASC, prediction_id ASC
           ) AS rn
    FROM core.tactical_predictions
    WHERE checkpoint_id IS NOT NULL
      AND prediction_role = 'advertised'
)
UPDATE core.tactical_predictions tp
SET checkpoint_id = NULL
FROM ranked_advertised r
WHERE tp.prediction_id = r.prediction_id
  AND r.rn > 1;

WITH ranked_evidence AS (
    SELECT prediction_id,
           ROW_NUMBER() OVER (
               PARTITION BY checkpoint_id, evidence_row_index
               ORDER BY (consumed_at IS NOT NULL) DESC, created_at ASC, prediction_id ASC
           ) AS rn
    FROM core.tactical_predictions
    WHERE checkpoint_id IS NOT NULL
      AND prediction_role = 'evidence_row'
      AND evidence_row_index IS NOT NULL
)
UPDATE core.tactical_predictions tp
SET checkpoint_id = NULL
FROM ranked_evidence r
WHERE tp.prediction_id = r.prediction_id
  AND r.rn > 1;

CREATE UNIQUE INDEX IF NOT EXISTS uq_tactical_predictions_checkpoint_advertised
    ON core.tactical_predictions (checkpoint_id, prediction_role)
    WHERE checkpoint_id IS NOT NULL
      AND prediction_role = 'advertised';

CREATE UNIQUE INDEX IF NOT EXISTS uq_tactical_predictions_checkpoint_evidence_row
    ON core.tactical_predictions (checkpoint_id, prediction_role, evidence_row_index)
    WHERE checkpoint_id IS NOT NULL
      AND prediction_role = 'evidence_row'
      AND evidence_row_index IS NOT NULL;

ALTER TABLE assessment.checkpoint_deliveries
    ADD COLUMN IF NOT EXISTS attempt_generation INTEGER NOT NULL DEFAULT 1;

DO $$ BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'assessment.checkpoint_deliveries'::regclass
          AND conname = 'checkpoint_deliveries_attempt_generation_check'
    ) THEN
        ALTER TABLE assessment.checkpoint_deliveries
            ADD CONSTRAINT checkpoint_deliveries_attempt_generation_check
            CHECK (attempt_generation >= 1);
    END IF;
END $$;

ALTER TABLE assessment.checkpoint_deliveries
    ADD COLUMN IF NOT EXISTS lease_expires_at TIMESTAMPTZ;

-- Do NOT backfill lease_expires_at on pre-095 'started' rows: pre-095
-- assessments did not link core.agent_state.checkpoint_id, so leaving
-- lease_expires_at NULL marks them as legacy non-reclaimable deliveries (never
-- double-stepped on keyed retry, and retired to 'failed' after 90 s when a
-- later checkpoint claims so upgrades never permanently block an identity).

CREATE INDEX IF NOT EXISTS idx_checkpoint_deliveries_started_lease
    ON assessment.checkpoint_deliveries (assessor, lease_expires_at)
    WHERE status = 'started';

COMMENT ON TABLE assessment.checkpoint_deliveries IS
    'Fenced assessment execution claims: post-095 started rows carry attempt_generation and non-NULL lease_expires_at (90s default, strictly above Python''s 60s handler timeout) and may be reclaimed with a bumped attempt_generation; pre-095 started rows keep lease_expires_at NULL (non-reclaimable, retired after 90s on later claims).';

INSERT INTO core.schema_migrations (version, name, applied_at)
VALUES (95, 'checkpoint_assessment_idempotency', now())
ON CONFLICT (version) DO NOTHING;

COMMIT;
