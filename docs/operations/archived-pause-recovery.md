# Reconcile an archived pause

A proof-carrying `start_session(resume=true)` checks pause history while
locking both status rows. If the archive sweep caught a paused agent and
the latest pause matches its stored token, resume restores both rows to
`paused`, keeps the token and clears the archive timestamps. The response
reports `previous_status=archived` and `status=paused`. Follow its recovery
guidance, starting with `self_recovery(action="check")`. A recorded release
after the matching pause allows an active return. Age alone cannot establish
release.

`archived_pause_pending` means the server cannot verify the pause history.
For example, a token may lack a matching pause, a release may name another
token, or a paused row or outstanding pause event may lack a token.

The database operator can repair a stale marker without unarchiving the
identity. Verify the UUID, pause generation and successful release against
the durable audit or review record first. If the pause is still in force or
the evidence is inconclusive, leave it held. Record the evidence and repair
in the operator log.

In psql, set `agent_id` and `pause_token` to the verified UUID and exact
stored timestamp. Set `agent_status` to the observed agent row status and
`identity_updated_at` to the exact `core.identities.updated_at` observed
during verification. For a missing token, use an empty `pause_token` only
after independently verifying that specific pause ended.
Run this transaction in the deployment's governance database.

```sql
BEGIN;
WITH locked AS (
    SELECT i.agent_id
      FROM core.agents a JOIN core.identities i ON i.agent_id = a.id
     WHERE a.id = :'agent_id' AND i.status = 'archived'
       AND a.status = :'agent_status'
       AND a.status IN ('archived', 'active', 'paused', 'waiting_input')
       AND i.updated_at = :'identity_updated_at'::timestamptz
       AND COALESCE(i.metadata->>'paused_at', '') = :'pause_token'
     FOR UPDATE OF a, i
), archived AS (
    UPDATE core.agents a
       SET status = 'archived', archived_at = COALESCE(a.archived_at, now()), updated_at = now()
      FROM locked WHERE a.id = locked.agent_id
    RETURNING a.id
)
UPDATE core.identities i
   SET metadata = (i.metadata - 'paused_at') || jsonb_build_object(
           'lifecycle_events',
           COALESCE(NULLIF(i.metadata->'lifecycle_events', 'null'::jsonb), '[]'::jsonb)
           || jsonb_build_array(jsonb_build_object(
               'event', 'pause_metadata_reconciled', 'timestamp', now(),
               'reason', 'Operator verified prior release of archived pause'))),
       updated_at = now()
  FROM archived WHERE i.agent_id = archived.id
RETURNING i.agent_id, i.status;
```

Commit only for one returned row with the expected UUID and archived status.
Otherwise roll back and recheck the current generation. Retry the original
proof-carrying `start_session(resume=true)` after commit. The repair completes
the archive on both rows and appends the verified reconciliation to the history.
