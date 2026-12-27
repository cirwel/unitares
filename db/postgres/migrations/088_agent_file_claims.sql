-- Claims an agent makes on the files it is working on (file_claim tool).
-- docs/proposals/active/agent-file-claims-v0.md. Separate from the edit leases
-- in lease_plane.surface_leases: a claim informs other agents, blocks no edit.
BEGIN;
CREATE TABLE IF NOT EXISTS core.file_claims (
    claim_id       UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    path           TEXT NOT NULL,
    holder_id      TEXT NOT NULL,
    -- SHA-256 of the client session id. The id itself is a binding credential.
    session_hash   TEXT,
    reason         TEXT NOT NULL,
    work           TEXT,
    claimed_at     TIMESTAMPTZ NOT NULL,
    expires_at     TIMESTAMPTZ NOT NULL,
    released_at    TIMESTAMPTZ,
    release_reason TEXT,
    overridden_by  TEXT,
    CONSTRAINT file_claims_release_reason CHECK (
        (released_at IS NULL AND release_reason IS NULL)
        OR (released_at IS NOT NULL AND release_reason IN ('released', 'expired', 'overridden'))
    ),
    CONSTRAINT file_claims_override CHECK (
        (overridden_by IS NOT NULL) = (release_reason IS NOT DISTINCT FROM 'overridden')
    )
);
CREATE UNIQUE INDEX IF NOT EXISTS file_claims_one_open_per_path
    ON core.file_claims (path) WHERE released_at IS NULL;
CREATE INDEX IF NOT EXISTS file_claims_open_by_holder
    ON core.file_claims (holder_id) WHERE released_at IS NULL;
INSERT INTO core.schema_migrations (version, name, applied_at)
VALUES (88, 'agent_file_claims', NOW()) ON CONFLICT (version) DO NOTHING;
COMMIT;
