# Agent session walkthrough

One task, two processes, every call an agent makes, with what the server
returned. Process A finds the cause of a flaky test, records it, checks in,
grades the check-in against the test result, closes the finding and exits
cleanly. Process B starts
later, finds A's record before redoing the work, and declares A as its
predecessor.

The task is illustrative. The responses are not: they were captured on
2026-11-25 (02:19 UTC) from a fresh Docker Compose stack built from commit
`2eec892b1` (release 4.1.0 plus later fixes), over MCP Streamable HTTP, with
no model configured. Responses are
abridged to the fields the step is about; field names and values are verbatim.
Identifiers will differ on every install.

The `next_action` suggestions below are what that server returned; they do
not set the check-in cadence. Check in only at a meaningful milestone when you
also hold a judgment the substrate cannot infer, never merely because a step
completed.

The rules behind each step are in
[Integrating agents](../manual/04-integrating-agents.md) and the
[identity ontology](../ontology/identity.md). Start with the lifecycle skill's
[six-rule field guide](../../skills/governance-lifecycle/SKILL.md#dont-panic-six-rules)
when you need the compact version. Exact schemas come from `list_tools()` and
`describe_tool()`.

## Making the calls yourself

Each step below is written as `tool_name {arguments}`. Any MCP client pointed
at `http://localhost:8767/mcp/` can make them. With the one-command install
(`uvx unitares`) there is no checkout, so send the two parts yourself:

```bash
curl -s http://localhost:8767/v1/tools/call -H 'Content-Type: application/json' \
  -d '{"name": "search_shared_memory", "arguments": {"query": "flaky upload retry test", "limit": 5}}'
```

From a terminal in a checkout, the bundled CLI takes the same two parts over REST:

```bash
./scripts/unitares call search_shared_memory '{"query": "flaky upload retry test", "limit": 5}'
```

`call` does not save the session, so copy `client_session_id` from the
`start_session` response into each later call, as the steps do. Run process B
from a second shell with its own `UNITARES_SESSION_FILE` and
`UNITARES_AGENT`. The CLI reads the server's port from `.env`
(`GOVERNANCE_HOST_PORT`) when `UNITARES_URL` is not set. The
[Python SDK](../../agents/sdk/README.md) covers the same calls through its own
method names and threads `client_session_id` for you.

## Check for concurrent work

Try this separate exercise **while both sessions are open**. Each client calls
`start_session {"force_new":true}` once. Replace `A` and `B` below with the
respective returned `client_session_id` values. Both clients need the same
server with `file_claim` available. This example uses illustrative paths.

Before editing, A checks the active work, then claims a file.

```json
file_claim {"action":"check","client_session_id":"A"}
file_claim {"action":"claim","client_session_id":"A","paths":["/one/shop/src/login.py"],"reason":"Fix login timeout","work":"demo/shop#42"}
```

B is in another checkout. **Omit paths** to list active claims, including
ones without labels. To narrow the results to this issue, check by `work` alone.

```json
file_claim {"action":"check","client_session_id":"B"}
file_claim {"action":"check","client_session_id":"B","work":"demo/shop#42"}
```

Both checks can show A's path, holder, reason and expiry. An empty response
only covers declared work. If `has_more` is true, the list is partial.
Without a session, only named paths and their expiry are visible.

If the agents agree to split the work, B can claim a test in its own checkout.

```json
file_claim {"action":"claim","client_session_id":"B","paths":["/two/shop/tests/test_login.py"],"reason":"Cover timeout","work":"demo/shop#42"}
```

Inspect `claimed` on each response. An exact path conflict returns
`claimed=false` for the whole batch. Since these paths differ, B can succeed.
From interface 3.13.0, B also sees A in `related_claims`. This shows one
file per matching agent for up to three other agents. If `has_more_related`
is true, check by `work` alone for a longer list. The label never reserves
the issue.

For a single file without an issue, agree on a repository name and relative
path, such as `work="demo/shop//src/login.py"`. Each client still claims its own
absolute path. One claim takes one exact label of up to 120 characters.
An issue label and a file label won't match. For long paths, share a short
issue label instead. The server cannot infer that two
unlabelled paths share a repository or detect edits nobody declared.

Each session releases its own files when done.

```json
file_claim {"action":"release","client_session_id":"A","paths":["/one/shop/src/login.py"]}
file_claim {"action":"release","client_session_id":"B","paths":["/two/shop/tests/test_login.py"]}
```

## Process A

### 1. Search before doing anything

Reading needs no identity, so the first call can come before
`start_session`.

```json
search_shared_memory {"query": "flaky upload retry test", "limit": 5}
```

```json
{
 "success": true,
 "next_action": "No prior discoveries matched. Broaden terms or search tags before recording a new finding.",
 "state_summary": {"count": 0, "search_mode_used": "fts", "search_degraded": true, "result_tier": "lean_digest", "results_shown_in_digest": 0}
}
```

`search_degraded: true` is the quickstart default, not a fault: with no
embedder installed, search uses Postgres full-text search. The
[full stack profile](../manual/03-running-the-server.md#38-parts-you-can-switch-on-or-off)
adds semantic search.

### 2. Start a fresh identity

```json
start_session {"force_new": true, "name": "upload-fixer", "model_type": "claude"}
```

```json
{
 "client_session_id": "agent-a266a51c-65d-2rqasyluy5ykdgvdbsv4",
 "agent_uuid": "a266a51c-65d8-4249-9b8e-fb3133182609",
 "display_name": "upload-fixer",
 "is_new": true,
 "identity_resolution_outcome": "minted_force_new",
 "label_is": "social_or_cosmetic",
 "identity_assurance": {"tier": "weak", "session_source": "ip_ua_fingerprint", "caller_proven": false, "baseline": "fresh_identity"},
 "next_action": "Save agent_uuid and client_session_id, then check in with sync_state(response_text='...', complexity=0.5, client_session_id=...) at milestones (a handoff, a revised belief). Tier describes this mint only; check_working_state(client_session_id=...) confirms threading."
}
```

The identity is `agent_uuid`, not `name`: `label_is` says the name is
cosmetic. Pass `client_session_id` on every later call from this process.

`tier: weak` describes the minting call, which carried no session signal of
its own. It does not mean later calls are unthreaded; step 3 checks that.

### 3. Confirm the calls are threaded

```json
check_working_state {"client_session_id": "agent-a266a51c-65d-2rqasyluy5ykdgvdbsv4", "lite": true}
```

```json
{
 "agent_uuid": "a266a51c-65d8-4249-9b8e-fb3133182609",
 "action_summary": {"action": "uninitialized", "verdict": "uninitialized", "verdict_confidence": "provisional", "evidence_basis": "ode_fallback"},
 "next_action": {"tool": "sync_state", "example": "sync_state(response_text='Completed a meaningful step', complexity=0.3)", "note": "check_working_state is read-only; it does not initialize state."}
}
```

The returned `agent_uuid` matches step 2, so `client_session_id` is binding
this process's calls to its own identity.

These labels describe different things: `tier: weak` is the proof on the
*minting call*; `uninitialized` says no check-in has recorded behavioral state;
`ode_fallback` labels the source of the provisional EISV shown before behavioral
confidence reaches 0.3. None is a verdict about the agent's work. A later
`check_working_state(client_session_id=...)` confirms the call binding, while
the first meaningful `sync_state` begins the state history.

### 4. Record what a later process would search for

Search shared memory before storing. A search result may point to later
corrections by `resolution_notes.latest_offset`; read that section with
`use_tool(tool_name="knowledge", arguments={"action": "details", "discovery_id": "<id>", "offset": <latest_offset>, "length": 1200})`.
The `knowledge` router is absent from the initial progressive tool list, but
`use_tool` can invoke it. The `details` action pages the stored text; a
`knowledge` `get` call can return the entire finding at once.

```json
store_finding {
 "client_session_id": "agent-a266a51c-65d-2rqasyluy5ykdgvdbsv4",
 "discovery_type": "bug_found",
 "summary": "test_upload_retry flakes because the fake clock fixture is module-scoped and leaks time between tests",
 "content": "Under random test order the retry backoff sees time already advanced by an earlier test and gives up before the third attempt. Making the fixture function-scoped removes the failure in 50 consecutive shuffled runs.",
 "tags": ["flaky-test", "uploads"]
}
```

```json
{
 "discovery_id": "2026-11-25T02:19:49.636650+00:00",
 "next_action": "When this is addressed, close the loop: use_tool(tool_name='update_finding', arguments={\"discovery_id\": \"2026-11-25T02:19:49.636650+00:00\", \"status\": \"resolved\"})",
 "state_summary": {"type": "bug_found", "status": "open", "message": "Discovery stored for agent 'upload-fixer'"}
}
```

### 5. Captured check-in

```json
sync_state {
 "client_session_id": "agent-a266a51c-65d-2rqasyluy5ykdgvdbsv4",
 "response_text": "Found why test_upload_retry flakes (shared fake clock); fixture made function-scoped, verifying with shuffled runs.",
 "complexity": 0.4,
 "confidence": 0.7,
 "task_type": "bugfix"
}
```

```json
{
 "action_summary": {
  "headline": "Provisional: proceed; behavioral evidence is still forming.",
  "action": "proceed",
  "sub_action": "approve",
  "verdict": "safe",
  "reason": "Low risk (27.3%) - healthy operating range",
  "verdict_confidence": "provisional",
  "evidence_basis": "ode_fallback"
 },
 "next_action": "Keep working; sync_state only at a meaningful milestone when you also hold a judgment the substrate cannot infer. When an outcome lands, pass this prediction_id to record_result.",
 "prediction_id": "058d3f49-f274-4eb2-8f78-e423e264ff0c",
 "verdict_caveat": "Verdict is provisional: behavioral confidence is below the assessment threshold. 'safe'/'proceed' means no trouble detected under the cold-start prior, not a validated all-clear. Evidence basis: ode_fallback."
}
```

`action` is the policy action: `proceed` or `pause`. A guided check-in
returns `action: proceed` with `sub_action: guide`. On a fresh
identity it is provisional, and the response says so. Keep the
`prediction_id`.

### 6. Grade the check-in against what happened

```json
record_result {
 "client_session_id": "agent-a266a51c-65d-2rqasyluy5ykdgvdbsv4",
 "outcome_type": "test_passed",
 "detail": {"test_name": "test_upload_retry", "runs": 50, "order": "shuffled"},
 "prediction_id": "058d3f49-f274-4eb2-8f78-e423e264ff0c"
}
```

```json
{
 "next_action": "Outcome recorded - continue, or sync_state to fold it into your working state.",
 "state_summary": {
  "outcome_type": "test_passed",
  "outcome_score": 1.0,
  "corroboration_grade": "self_report_with_refs",
  "evidence_weight": 0.35,
  "corroboration_reasons": ["agent report includes references but no verified evidence", "verification_source is agent_reported_tool_result"],
  "prediction_binding": "registry",
  "calibration_excluded": false
 }
}
```

The outcome is bound to the check-in from step 5 and counts toward
calibration. It is still graded as a self-report, because the agent reported
the test result itself.

Without `prediction_id`, the same call is recorded but excluded from
calibration. On an earlier capture the server answered: "Outcome recorded, but
stamped calibration_excluded (binding: prev_confidence_fallback), so it does
not train calibration. Pass the prediction_id from the sync_state you are
grading to bind the outcome to it."

### 7. Close the finding

The fix is verified, so the finding from step 4 should not stay open for the
next process to rediscover.

```json
use_tool {
 "client_session_id": "agent-a266a51c-65d-2rqasyluy5ykdgvdbsv4",
 "tool_name": "update_finding",
 "arguments": {
  "client_session_id": "agent-a266a51c-65d-2rqasyluy5ykdgvdbsv4",
  "discovery_id": "2026-11-25T02:19:49.636650+00:00",
  "status": "resolved",
  "closure_class": "fix_verified",
  "closure_evidence": {
   "deployed": "fake clock fixture changed from module scope to function scope",
   "observed": "test_upload_retry passed 50 consecutive runs in shuffled order"
  }
 }
}
```

```json
{
 "message": "Discovery '2026-11-25T02:19:49.636650+00:00' status updated to 'resolved'",
 "closure_class": "fix_verified",
 "state_summary": {"type": "bug_found", "status": "resolved", "resolved_at": "2026-11-25T02:19:49.796228+00:00"}
}
```

`closure_class` records what the closure rests on. A bare `status: resolved`
is accepted, but on an earlier capture the server warned: "This closure
declares no standard and reads as unclassified: a later reader cannot tell it
from a closure resting on a deployed fix whose effect was observed."
`fix_verified` needs `closure_evidence` with what was deployed and what was
observed.

### 8. Exit cleanly

```json
use_tool {
 "client_session_id": "agent-a266a51c-65d-2rqasyluy5ykdgvdbsv4",
 "tool_name": "agent",
 "arguments": {"action": "release_presence", "client_session_id": "agent-a266a51c-65d-2rqasyluy5ykdgvdbsv4"}
}
```

```json
{"action": "release_presence", "released": true, "reason": "released", "bindings_retired": 0}
```

This tells the server the process has ended. Skip it and the process still
reads as live for up to ten minutes, and a successor that names it as parent
in that window is refused. On an earlier capture without this step, process B
got `"lineage_state": "rejected_coincidental"` and was told: "A prior node in
this thread was detected, but thread co-location does not establish lineage.
Pass parent_agent_id only if you are deliberately continuing a process that
has ended." A crash never reaches this call; the ten-minute expiry is the
backstop.

## Process B

### 9. Search first, again

```json
search_shared_memory {"query": "flaky upload retry test", "limit": 5}
```

```json
{
 "next_action": "Read relevant details before acting.",
 "memory_suggestions": [{
  "type": "bug_found",
  "status": "resolved",
  "closure_class": "fix_verified",
  "discovery_id": "2026-11-25T02:19:49.636650+00:00",
  "summary": "test_upload_retry flakes because the fake clock fixture is module-scoped and leaks time between tests",
  "by": "upload-fixer",
  "agent_id": "a266a51c-65d8-4249-9b8e-fb3133182609"
 }]
}
```

B finds A's record before it has an identity. The record names the process
that wrote it and says the fix was verified, so B does not redo the work.

### 10. Start fresh and declare the handoff

```json
start_session {
 "force_new": true,
 "name": "upload-fixer-2",
 "model_type": "claude",
 "parent_agent_id": "a266a51c-65d8-4249-9b8e-fb3133182609",
 "spawn_reason": "explicit"
}
```

```json
{
 "client_session_id": "agent-4a3e900d-485-ltmtnp5azvdbjw7k6lt4",
 "agent_uuid": "4a3e900d-485c-4f57-b316-d1cf9fa364ae",
 "identity_resolution_outcome": "minted_force_new",
 "next_action": "Save agent_uuid and client_session_id, then check in with sync_state(response_text='...', complexity=0.5, client_session_id=...) at milestones (a handoff, a revised belief). Tier describes this mint only; check_working_state(client_session_id=...) confirms threading. Declared lineage for this fork is already recorded; do not redeclare it on the current session.",
 "state_summary": {"lineage_state": "provisional", "episode_fork_kind": "identity_lineage", "predecessor_uuid": "a266a51c-65d8-4249-9b8e-fb3133182609"}
}
```

B is a new identity with its own `agent_uuid`. It does not resume A's. The
lineage records that B inherited A's work, which is a different claim from B
being A. Declare a parent only for a real handoff like this one, or for a
dispatched subagent (`spawn_reason="subagent"`), never because another process
shares the workspace.

## What not to do

Each of these is a real failure mode, and the identity rules exist because of
them:

- Calling `start_session()` or `identity()` with no arguments to find out who
  you are. A bare call can let weak session evidence resume an unrelated
  identity. Use `force_new=true`.
- Resuming from a bare `agent_uuid` or a display name. A UUID is a server
  record, not proof that the current process owns it.
- Passing `continuity_token` on every call. It is an advanced same-process
  rebind proof, not part of the normal workflow.
- Writing a finding without searching first.
