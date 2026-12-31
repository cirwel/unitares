-- Response completion has always set core.identities to waiting_input.
-- Allow the same state on the second row locked by checkpoint admission.
BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE core.agents
    DROP CONSTRAINT IF EXISTS agents_status_check,
    ADD CONSTRAINT agents_status_check
        CHECK (status IN ('active', 'paused', 'archived', 'waiting_input'));

-- Only repair the old partial completion. Never activate a waiting agent,
-- clear a pause, or infer completion from unrelated status drift.
UPDATE core.agents a
   SET status = 'waiting_input'
  FROM core.identities i
 WHERE i.agent_id = a.id
   AND a.status = 'active' AND i.status = 'waiting_input'
   AND a.archived_at IS NULL AND i.disabled_at IS NULL
   AND i.metadata->'response_completed' = 'true'::jsonb
   AND i.metadata->>'paused_at' IS NULL;

INSERT INTO core.schema_migrations (version, name)
VALUES (92, 'agent_waiting_input')
ON CONFLICT (version) DO NOTHING;
COMMIT;
