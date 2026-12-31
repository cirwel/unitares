-- 093_registry_commit_versions.sql
--
-- A per-agent version that increases in commit order across core.agents and
-- core.identities, whatever code path writes them.
--
-- updated_at cannot order writes: now() is the transaction's start time, so a
-- transaction that starts first and commits second leaves the older stamp on
-- the newer row. Writers also include core.upsert_identity, which merges the
-- caller's metadata over the stored keys (metadata || p_metadata), so a
-- counter kept inside metadata can stand still or be overwritten with an
-- older value.
--
-- The bump runs in a DEFERRABLE INITIALLY DEFERRED constraint trigger, which
-- fires at COMMIT. Its upsert locks the agent's core.registry_versions row
-- until the commit finishes, so a second writer of the same agent waits there
-- and reads the first one's committed version: version order is commit order.
-- Taking that lock last, at commit, adds no new lock-order cycle with the
-- agents and identities row locks writers already hold. A reader joins the
-- row in the same statement, so the version it sees is the version of the row
-- state it sees. A missing row reads as 0. A version row is deleted with its
-- agent (agent ids are UUIDs and are not reused), and the bump skips an agent
-- that the same transaction deleted before commit.
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS core.registry_versions (
    agent_id   TEXT PRIMARY KEY REFERENCES core.agents(id) ON DELETE CASCADE,
    version    BIGINT NOT NULL DEFAULT 0 CHECK (version >= 0),
    last_xact  xid8
);

-- Re-runnable: a table created without the foreign key gains it here.
DELETE FROM core.registry_versions rv
 WHERE NOT EXISTS (SELECT 1 FROM core.agents a WHERE a.id = rv.agent_id);
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
         WHERE conrelid = 'core.registry_versions'::regclass AND contype = 'f'
    ) THEN
        ALTER TABLE core.registry_versions
            ADD CONSTRAINT registry_versions_agent_id_fkey
            FOREIGN KEY (agent_id) REFERENCES core.agents(id) ON DELETE CASCADE;
    END IF;
END $$;

COMMENT ON TABLE core.registry_versions IS
    'Commit-ordered per-agent version of core.agents + core.identities, bumped once per writing transaction at commit (migration 093).';

CREATE OR REPLACE FUNCTION core.bump_registry_version()
RETURNS TRIGGER AS $$
DECLARE
    v_agent_id TEXT;
BEGIN
    IF TG_TABLE_NAME = 'agents' THEN
        v_agent_id := NEW.id;
    ELSE
        v_agent_id := NEW.agent_id;
    END IF;

    INSERT INTO core.registry_versions AS rv (agent_id, version, last_xact)
    SELECT v_agent_id, 1, pg_current_xact_id()
     WHERE EXISTS (SELECT 1 FROM core.agents WHERE id = v_agent_id)
    ON CONFLICT (agent_id) DO UPDATE
        SET version = rv.version + 1,
            last_xact = EXCLUDED.last_xact
        WHERE rv.last_xact IS DISTINCT FROM EXCLUDED.last_xact;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_agents_registry_version ON core.agents;
CREATE CONSTRAINT TRIGGER trg_agents_registry_version
    AFTER INSERT OR UPDATE ON core.agents
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION core.bump_registry_version();

DROP TRIGGER IF EXISTS trg_identities_registry_version ON core.identities;
CREATE CONSTRAINT TRIGGER trg_identities_registry_version
    AFTER INSERT OR UPDATE ON core.identities
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION core.bump_registry_version();

INSERT INTO core.registry_versions (agent_id, version)
SELECT id, 0 FROM core.agents
ON CONFLICT (agent_id) DO NOTHING;

INSERT INTO core.schema_migrations (version, name)
VALUES (93, 'registry_commit_versions')
ON CONFLICT (version) DO NOTHING;
COMMIT;
