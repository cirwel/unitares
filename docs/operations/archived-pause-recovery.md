# Reconcile an archived pause

A proof-carrying resume checks the latest recorded pause and its release while
holding both status rows. An archived identity with incomplete history can
return `archived_pause_pending`. Age alone cannot establish release.

The database operator can repair a stale marker without unarchiving the
identity. Verify the UUID, pause generation and successful release against
the durable audit or review record first. If the pause is still in force or
the evidence is inconclusive, leave it held. Record the evidence and repair
in the operator log.

In psql, set `agent_id` and `pause_token` to the verified UUID and exact
stored timestamp. Set `agent_status` to the observed agent row status. If
a partial archive left a paused agent without a token, use an empty
`pause_token` only after independently verifying that specific pause ended.
Run this transaction in the deployment's governance database.

```sql
BEGIN;
WITH locked AS (
    SELECT i.agent_id
      FROM core.agents a JOIN core.identities i ON i.agent_id = a.id
     WHERE a.id = :'agent_id' AND i.status = 'archived'
       AND a.status = :'agent_status'
       AND a.status IN ('archived', 'active', 'paused', 'waiting_input')
       AND (i.metadata->>'paused_at' = :'pause_token'
            OR (a.status = 'paused' AND :'pause_token' = ''
                AND i.metadata->>'paused_at' IS NULL))
     FOR UPDATE OF a, i
), archived AS (
    UPDATE core.agents a
       SET status = 'archived', archived_at = COALESCE(a.archived_at, now()), updated_at = now()
      FROM locked WHERE a.id = locked.agent_id
    RETURNING a.id
)
UPDATE core.identities i
   SET metadata = i.metadata - 'paused_at', updated_at = now()
  FROM archived WHERE i.agent_id = archived.id
RETURNING i.agent_id, i.status;
```

Commit only for one returned row with the expected UUID and archived status.
Otherwise roll back and recheck the current generation. Retry the original
proof-carrying `start_session(resume=true)` after commit. The repair completes
the archive on both rows and leaves the lifecycle history intact.
