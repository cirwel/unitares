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
-- identities row locks writers already hold. That holds only while the
-- constraints stay deferred: SET CONSTRAINTS ... IMMEDIATE would take these
-- locks mid-transaction, so runtime code and migrations must not use it. A reader joins the row in the
-- same statement, so the version it sees is the version of the row state it
-- sees. A missing row reads as 0. Deleting only an identity row bumps its
-- agent's version. Deleting an agent removes its version row in the same
-- sorted commit-time pass; there is deliberately no foreign key, because an
-- ON DELETE CASCADE would lock the version row during the DELETE statement,
-- outside agent_id order, and could deadlock with a concurrent identity
-- writer waiting at commit. Agent ids are UUIDs and are not reused.
BEGIN;
SET LOCAL lock_timeout = '5s';

CREATE TABLE IF NOT EXISTS core.registry_versions (
    agent_id   TEXT PRIMARY KEY,
    version    BIGINT NOT NULL DEFAULT 0 CHECK (version >= 0),
    last_xact  xid8
);

CREATE OR REPLACE FUNCTION core.note_registry_write()
RETURNS TRIGGER AS $$
DECLARE
    v_ids TEXT[];
BEGIN
    -- Nested, not AND-chained: PL/pgSQL may evaluate every operand, and
    -- OLD.id / OLD.agent_id exist only on their own table.
    IF TG_TABLE_NAME = 'agents' THEN
        IF TG_OP = 'INSERT' THEN
            v_ids := ARRAY[NEW.id];
        ELSIF TG_OP = 'DELETE' THEN
            v_ids := ARRAY[OLD.id];
        ELSE
            v_ids := ARRAY[OLD.id, NEW.id];
        END IF;
    ELSE
        IF TG_OP = 'INSERT' THEN
            v_ids := ARRAY[NEW.agent_id];
        ELSIF TG_OP = 'DELETE' THEN
            v_ids := ARRAY[OLD.agent_id];
        ELSE
            v_ids := ARRAY[OLD.agent_id, NEW.agent_id];
        END IF;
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
    v_id TEXT;
BEGIN
    IF v_touched IS NULL OR v_touched = '' THEN
        RETURN NULL;
    END IF;
    PERFORM set_config('unitares.registry_touched', '', true);

    -- One pass in agent_id order, so every version-row lock a transaction
    -- takes, whether bump or delete, follows one global order.
    FOR v_id IN
        SELECT DISTINCT unnest(string_to_array(rtrim(v_touched, E'\n'), E'\n')) AS id
         ORDER BY id
    LOOP
        IF EXISTS (SELECT 1 FROM core.agents WHERE id = v_id) THEN
            INSERT INTO core.registry_versions AS rv (agent_id, version, last_xact)
            VALUES (v_id, 1, pg_current_xact_id())
            ON CONFLICT (agent_id) DO UPDATE
                SET version = rv.version + 1,
                    last_xact = EXCLUDED.last_xact
                WHERE rv.last_xact IS DISTINCT FROM EXCLUDED.last_xact;
        ELSE
            DELETE FROM core.registry_versions WHERE agent_id = v_id;
        END IF;
    END LOOP;
    RETURN NULL;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_agents_registry_noted ON core.agents;
CREATE TRIGGER trg_agents_registry_noted
    AFTER INSERT OR UPDATE OR DELETE ON core.agents
    FOR EACH ROW EXECUTE FUNCTION core.note_registry_write();

DROP TRIGGER IF EXISTS trg_identities_registry_noted ON core.identities;
CREATE TRIGGER trg_identities_registry_noted
    AFTER INSERT OR UPDATE OR DELETE ON core.identities
    FOR EACH ROW EXECUTE FUNCTION core.note_registry_write();

DROP TRIGGER IF EXISTS trg_agents_registry_version ON core.agents;
CREATE CONSTRAINT TRIGGER trg_agents_registry_version
    AFTER INSERT OR UPDATE OR DELETE ON core.agents
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION core.bump_registry_version();

DROP TRIGGER IF EXISTS trg_identities_registry_version ON core.identities;
CREATE CONSTRAINT TRIGGER trg_identities_registry_version
    AFTER INSERT OR UPDATE OR DELETE ON core.identities
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION core.bump_registry_version();

-- Statements that lock core.registry_versions itself come after the trigger
-- DDL on core.agents and core.identities, so a re-run takes table locks in
-- the same order a registry writer's commit does (agents/identities first,
-- then registry_versions) and cannot deadlock with one.
-- Re-runnable: drop the cascading foreign key an earlier draft added.
ALTER TABLE core.registry_versions
    DROP CONSTRAINT IF EXISTS registry_versions_agent_id_fkey;
DELETE FROM core.registry_versions rv
 WHERE NOT EXISTS (SELECT 1 FROM core.agents a WHERE a.id = rv.agent_id);

COMMENT ON TABLE core.registry_versions IS
    'Commit-ordered per-agent version of core.agents + core.identities, bumped once per writing transaction at commit (migration 093).';

INSERT INTO core.registry_versions (agent_id, version)
SELECT id, 0 FROM core.agents
ON CONFLICT (agent_id) DO NOTHING;

INSERT INTO core.schema_migrations (version, name)
VALUES (93, 'registry_commit_versions')
ON CONFLICT (version) DO NOTHING;
COMMIT;
