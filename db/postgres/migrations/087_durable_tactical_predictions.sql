-- Durable tactical forecast registry so check-in predictions survive server
-- restarts on both assessed and no-assessor (UNITARES_CHECKIN_ASSESSOR=none)
-- servers, linked to core.checkpoints when accepted. Expired unconsumed rows
-- older than 7 days are pruned periodically by tactical_prediction_cleanup_task
-- (prune_expired_tactical_predictions); consumed rows remain while their
-- audit.outcome_prediction_bindings ledger row exists and are retired with it
-- when manual operator retention (audit.cleanup_outcome_prediction_bindings via
-- audit.drop_old_outcome_partitions) runs.
BEGIN;

CREATE TABLE IF NOT EXISTS core.tactical_predictions (
    prediction_id TEXT PRIMARY KEY
        CHECK (char_length(prediction_id) BETWEEN 1 AND 128),
    agent_id TEXT NOT NULL
        CHECK (char_length(agent_id) BETWEEN 1 AND 255),
    checkpoint_id UUID REFERENCES core.checkpoints(checkpoint_id) ON DELETE SET NULL,
    prediction_role TEXT NOT NULL DEFAULT 'advertised'
        CHECK (prediction_role IN ('advertised', 'evidence_row')),
    evidence_row_index INTEGER
        CHECK (evidence_row_index IS NULL OR evidence_row_index >= 0),
    confidence DOUBLE PRECISION NOT NULL
        CHECK (
            confidence >= 0.0
            AND confidence <= 1.0
            AND confidence <> 'NaN'::double precision
        ),
    decision_action TEXT
        CHECK (decision_action IS NULL OR char_length(decision_action) <= 64),
    created_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
    expires_at TIMESTAMPTZ NOT NULL,
    consumed_at TIMESTAMPTZ,
    consumed_outcome_id UUID,
    CHECK (expires_at >= created_at),
    CHECK (
        (prediction_role = 'advertised' AND evidence_row_index IS NULL)
        OR (prediction_role = 'evidence_row')
    ),
    CHECK (
        (consumed_at IS NULL AND consumed_outcome_id IS NULL)
        OR (consumed_at IS NOT NULL AND consumed_outcome_id IS NOT NULL)
    )
);

-- Ensure pre-existing core.tactical_predictions tables created before ON DELETE
-- SET NULL was added are upgraded idempotently when this migration re-runs.
ALTER TABLE core.tactical_predictions
    DROP CONSTRAINT IF EXISTS tactical_predictions_checkpoint_id_fkey;

ALTER TABLE core.tactical_predictions
    ADD CONSTRAINT tactical_predictions_checkpoint_id_fkey
    FOREIGN KEY (checkpoint_id) REFERENCES core.checkpoints(checkpoint_id)
    ON DELETE SET NULL;

CREATE INDEX IF NOT EXISTS idx_tactical_predictions_agent_created
    ON core.tactical_predictions (agent_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_tactical_predictions_checkpoint
    ON core.tactical_predictions (checkpoint_id)
    WHERE checkpoint_id IS NOT NULL;

COMMENT ON TABLE core.tactical_predictions IS
    'Durable tactical forecasts minted at check-in (both assessed and no-assessor core profile), surviving process restarts for explicit prediction_id outcome binding.';

CREATE OR REPLACE FUNCTION audit.cleanup_outcome_prediction_bindings(
    p_retention_days INTEGER DEFAULT 365
)
RETURNS BIGINT AS $$
DECLARE
    v_deleted BIGINT;
BEGIN
    IF p_retention_days < 0 THEN
        RAISE EXCEPTION 'retention days must be non-negative';
    END IF;

    DELETE FROM audit.outcome_prediction_bindings binding
    WHERE binding.canonical_outcome_ts
              < now() - make_interval(hours => p_retention_days * 24)
      AND NOT EXISTS (
          SELECT 1 FROM audit.outcome_events outcome
          WHERE outcome.ts = binding.canonical_outcome_ts
            AND outcome.outcome_id = binding.canonical_outcome_id
      )
      AND NOT EXISTS (
          SELECT 1 FROM audit.outcome_calibration_deliveries delivery
          WHERE delivery.outcome_id = binding.canonical_outcome_id
            AND delivery.completed_at IS NULL
      );
    GET DIAGNOSTICS v_deleted = ROW_COUNT;

    DELETE FROM audit.outcome_calibration_deliveries delivery
    WHERE delivery.completed_at IS NOT NULL
      AND delivery.outcome_ts < now() - make_interval(hours => p_retention_days * 24)
      AND NOT EXISTS (
          SELECT 1 FROM audit.outcome_prediction_bindings binding
          WHERE binding.canonical_outcome_id = delivery.outcome_id
      )
      AND NOT EXISTS (
          SELECT 1 FROM audit.outcome_events outcome
          WHERE outcome.ts = delivery.outcome_ts
            AND outcome.outcome_id = delivery.outcome_id
      );

    DELETE FROM core.tactical_predictions tp
    WHERE (
        tp.consumed_at IS NULL
        AND tp.expires_at < now() - make_interval(hours => LEAST(p_retention_days, 7) * 24)
    )
    OR (
        tp.consumed_at IS NOT NULL
        AND tp.expires_at < now() - make_interval(hours => p_retention_days * 24)
        AND NOT EXISTS (
            SELECT 1 FROM audit.outcome_prediction_bindings binding
            WHERE binding.agent_id = tp.agent_id
              AND binding.prediction_id = tp.prediction_id
        )
    );

    RETURN v_deleted;
END;
$$ LANGUAGE plpgsql;

INSERT INTO core.schema_migrations (version, name, applied_at)
VALUES (87, 'durable_tactical_predictions', now())
ON CONFLICT (version) DO NOTHING;

COMMIT;
