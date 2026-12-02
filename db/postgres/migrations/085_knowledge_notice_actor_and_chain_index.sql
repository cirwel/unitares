-- Suppress self-echoing knowledge_changes notices for session-proven writers
-- while preserving prior unread cross-agent notices, and index response_to_id
-- for fast recursive response-chain traversal.
BEGIN;

CREATE INDEX IF NOT EXISTS idx_discoveries_response_to_id
    ON knowledge.discoveries (response_to_id)
    WHERE response_to_id IS NOT NULL;

CREATE OR REPLACE FUNCTION knowledge.capture_change_notice()
RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    recipients text[];
    lock_recipients text[];
    target text;
    changed text[];
    v_actor text;
BEGIN
    IF TG_OP='UPDATE' THEN
        SELECT array_agg(n.key ORDER BY n.key) INTO changed
        FROM jsonb_each(to_jsonb(NEW)) n
        WHERE n.key NOT IN ('updated_at', 'search_vector')
          AND n.value IS DISTINCT FROM to_jsonb(OLD)->n.key;
        IF changed IS NULL THEN RETURN NEW; END IF;
    ELSE
        changed := ARRAY['created'];
    END IF;
    v_actor := nullif(current_setting('unitares.knowledge_actor_id', true), '');
    -- Match normalize_tags() canonical form; punctuation folds to hyphens.
    -- Exact UUID tags only; prose and display names cannot address a session.
    SELECT array_agg(DISTINCT r ORDER BY r) INTO recipients FROM (
        SELECT NEW.agent_id AS r WHERE TG_OP='UPDATE'
        UNION ALL
        SELECT substring(t FROM 14) FROM unnest(NEW.tags) t
        WHERE t ~ '^notify-agent-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
    ) q WHERE r IS NOT NULL AND r <> '';
    -- Lock old and new recipients before deleting queue rows. The reader takes
    -- the same preference-before-queue order, so ack cannot deadlock this write.
    SELECT array_agg(DISTINCT r ORDER BY r) INTO lock_recipients FROM (
        SELECT unnest(coalesce(recipients, ARRAY[]::text[])) AS r
        UNION ALL
        SELECT recipient FROM knowledge.change_notices WHERE discovery_id=NEW.id
    ) q;
    FOREACH target IN ARRAY coalesce(lock_recipients, ARRAY[]::text[]) LOOP
        INSERT INTO knowledge.notice_preferences(recipient) VALUES(target) ON CONFLICT DO NOTHING;
        PERFORM 1 FROM knowledge.notice_preferences WHERE recipient=target FOR UPDATE;
    END LOOP;
    -- A removed mention must not leave a pointer to the formerly addressed row.
    -- Keep v_actor in `recipients` above so a self-edit never deletes an
    -- earlier unread notice that another agent queued for the owner.
    DELETE FROM knowledge.change_notices WHERE discovery_id=NEW.id
        AND NOT (recipient=ANY(coalesce(recipients, ARRAY[]::text[])));
    FOREACH target IN ARRAY coalesce(recipients, ARRAY[]::text[]) LOOP
        IF v_actor IS NOT NULL AND target = v_actor THEN
            CONTINUE;
        END IF;
        INSERT INTO knowledge.change_notices(recipient, discovery_id, change_kind, changed_fields)
            VALUES(target, NEW.id, lower(TG_OP), changed)
        ON CONFLICT (recipient, discovery_id) DO UPDATE SET
            revision=gen_random_uuid(), changed_at=clock_timestamp(),
            change_kind=EXCLUDED.change_kind,
            changed_fields=(SELECT array_agg(DISTINCT f ORDER BY f)
                FROM unnest(knowledge.change_notices.changed_fields || EXCLUDED.changed_fields) f);
        PERFORM knowledge.trim_change_notices(target);
    END LOOP;
    RETURN NEW;
END $$;

INSERT INTO core.schema_migrations(version, name)
VALUES (85, 'knowledge_notice_actor_and_chain_index')
ON CONFLICT (version) DO NOTHING;

COMMIT;
