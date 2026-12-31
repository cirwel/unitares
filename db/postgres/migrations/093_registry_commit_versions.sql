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
-- Every INSERT, UPDATE or DELETE on either table records the agent id in a
-- transaction-local setting (an immediate trigger that takes no locks). At
-- COMMIT, the first of the DEFERRABLE INITIALLY DEFERRED constraint triggers
-- bumps every recorded agent once, in agent_id order, and the rest find
-- nothing left to do. Each upsert locks that agent's core.registry_versions
-- row until the commit finishes, so a second writer of the same agent waits
-- there and reads the first one's committed version: version order is commit
-- order. The version locks are taken last, at commit, and always in agent_id
-- order, so they form no cycle with each other or with the agents and
-- identities row locks writers already hold. A reader joins the row in the
-- same statement, so the version it sees is the version of the row state it
-- sees. A missing row reads as 0. A version row is deleted with its agent
-- (agent ids are UUIDs and are not reused); the bump skips an agent the same
-- transaction deleted before commit, and deleting only an identity row bumps
-- its agent's version.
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

CREATE OR REPLACE FUNCTION core.note_registry_write()
RETURNS TRIGGER AS $$
DECLARE
    v_ids TEXT[];
BEGIN
    IF TG_TABLE_NAME = 'agents' THEN
        v_ids := ARRAY[NEW.id];
    ELSIF TG_OP = 'DELETE' THEN
        v_ids := ARRAY[OLD.agent_id];
    ELSIF TG_OP = 'UPDATE' AND OLD.agent_id IS DISTINCT FROM NEW.agent_id THEN
        v_ids := ARRAY[OLD.agent_id, NEW.agent_id];
    ELSE
        v_ids := ARRAY[NEW.agent_id];
    END IF;
    PERFORM set_config(
        'unitares.registry_touched',
        COALESCE(current_setting('unitares.registry_touched', true), '')
            || array_to_string(v_ids, E'\n') || E'\n',
        true);
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

CREATE OR REPLACE FUNCTION core.bump_registry_version()
RETURNS TRIGGER AS $$
DECLARE
    v_touched TEXT := current_setting('unitares.registry_touched', true);
BEGIN
    IF v_touched IS NULL OR v_touched = '' THEN
        RETURN NULL;
    END IF;
    PERFORM set_config('unitares.registry_touched', '', true);

    -- Sorted, so concurrent multi-agent commits lock version rows in one
    -- global order.
    INSERT INTO core.registry_versions AS rv (agent_id, version, last_xact)
    SELECT t.id, 1, pg_current_xact_id()
      FROM (SELECT DISTINCT unnest(string_to_array(rtrim(v_touched, E'\n'), E'\n')) AS id) t
     WHERE EXISTS (SELECT 1 FROM core.agents a WHERE a.id = t.id)
     ORDER BY t.id
    ON CONFLICT (agent_id) DO UPDATE
        SET version = rv.version + 1,
            last_xact = EXCLUDED.last_xact
        WHERE rv.last_xact IS DISTINCT FROM EXCLUDED.last_xact;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_agents_registry_noted ON core.agents;
CREATE TRIGGER trg_agents_registry_noted
    AFTER INSERT OR UPDATE ON core.agents
    FOR EACH ROW EXECUTE FUNCTION core.note_registry_write();

DROP TRIGGER IF EXISTS trg_identities_registry_noted ON core.identities;
CREATE TRIGGER trg_identities_registry_noted
    AFTER INSERT OR UPDATE OR DELETE ON core.identities
    FOR EACH ROW EXECUTE FUNCTION core.note_registry_write();

DROP TRIGGER IF EXISTS trg_agents_registry_version ON core.agents;
CREATE CONSTRAINT TRIGGER trg_agents_registry_version
    AFTER INSERT OR UPDATE ON core.agents
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION core.bump_registry_version();

DROP TRIGGER IF EXISTS trg_identities_registry_version ON core.identities;
CREATE CONSTRAINT TRIGGER trg_identities_registry_version
    AFTER INSERT OR UPDATE OR DELETE ON core.identities
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION core.bump_registry_version();

INSERT INTO core.registry_versions (agent_id, version)
SELECT id, 0 FROM core.agents
ON CONFLICT (agent_id) DO NOTHING;

INSERT INTO core.schema_migrations (version, name)
VALUES (93, 'registry_commit_versions')
ON CONFLICT (version) DO NOTHING;
COMMIT;
