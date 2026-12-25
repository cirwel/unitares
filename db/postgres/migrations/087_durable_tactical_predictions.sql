-- Durable tactical forecast registry so check-in predictions survive server
-- restarts on both assessed and no-assessor (UNITARES_CHECKIN_ASSESSOR=none)
-- servers, linked to core.checkpoints when accepted.
BEGIN;

CREATE TABLE IF NOT EXISTS core.tactical_predictions (
    prediction_id TEXT PRIMARY KEY
        CHECK (char_length(prediction_id) BETWEEN 1 AND 128),
    agent_id TEXT NOT NULL
        CHECK (char_length(agent_id) BETWEEN 1 AND 255),
    checkpoint_id UUID REFERENCES core.checkpoints(checkpoint_id),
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

CREATE INDEX IF NOT EXISTS idx_tactical_predictions_agent_created
    ON core.tactical_predictions (agent_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_tactical_predictions_checkpoint
    ON core.tactical_predictions (checkpoint_id)
    WHERE checkpoint_id IS NOT NULL;

COMMENT ON TABLE core.tactical_predictions IS
    'Durable tactical forecasts minted at check-in (both assessed and no-assessor core profile), surviving process restarts for explicit prediction_id outcome binding.';

INSERT INTO core.schema_migrations (version, name, applied_at)
VALUES (87, 'durable_tactical_predictions', now())
ON CONFLICT (version) DO NOTHING;

COMMIT;
