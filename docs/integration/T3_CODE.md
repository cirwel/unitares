# Use UNITARES with T3 Code

Use T3 Code to run agents, delegate work and hand off a thread. Agents connected
to the same UNITARES server can also look up decisions and corrections that
someone recorded outside the thread.

## Connect once

[T3 Code shares MCP servers with supported agents](https://github.com/pingdotgg/t3code/blob/main/docs/user/tools.md#mcp-servers),
including Grok Build. OpenCode 1.x receives them only when T3 starts the
OpenCode server. For Muse Code, [connect directly](MCP_CLIENTS.md#routes).

In **Settings → Tools**, choose the environment where the agents run and
**All projects**. For a [single project](https://github.com/pingdotgg/t3code/blob/main/docs/user/tools.md#per-project),
ask the agent to add the server there. Check **Found in your agents** and
[plugin connections](MCP_CLIENTS.md#plugins-and-skills) first to avoid duplicate tools.

If you need a connection, add an MCP server named `unitares` using one option below.

| Where UNITARES runs | What to enter |
|---|---|
| Locally, on demand ([install uv first](../manual/02-install.md#on-your-own-machine)) | Command `uvx`, single argument `unitares` |
| Already running in the agent’s environment | URL `http://localhost:8767/mcp/` |
| On another machine | Its [reachable HTTPS endpoint](REMOTE_CONNECTORS.md). `localhost` refers to the agent’s machine. |

Start a new thread or use **Restart agent session**. This connection check
works even before the agent calls `start_session`.

> Call UNITARES `list_tools(lite=true)` and show me the interface version.
> Then run `search_shared_memory(query="upload retry", limit=1)` and report the count.

An empty result is fine. If tools are missing, check the project’s
server override and the agent’s [MCP support](https://github.com/pingdotgg/t3code/blob/main/docs/user/tools.md#mcp-servers).
If two agents see different records, check that both reach the same server.

## Check a decision at handoff

Suppose Claude’s handoff says “keep the manual retry button.” Give the next
agent, such as Codex or Gemini, this prompt before it changes the upload code.

> Did the user rule out automatic upload retries? Check the messages you can see
> and search the T3 conversation if available. If the evidence is incomplete,
> search across authors with `search_shared_memory(query="upload retry")`.
> Follow `discovery_retrieval_options.open_one` to read matching records.
> Check corrections and later replies. Cite the user’s decision separately from
> agent suggestions. If it’s still unclear, ask for the original reply.

## Keep each agent’s work separate

Before writing to UNITARES, each new agent process calls `start_session(force_new=true)`
once unless already bound. It passes its own `client_session_id` on writes.
Never copy that ID into a handoff. Choose the [start arguments](../ontology/identity.md#operational-contract)
according to who is doing the work.

| Situation | Extra arguments to `start_session` |
|---|---|
| Independent agents sharing a project or thread | None |
| Delegated child that writes to UNITARES | `parent_agent_id` set to the dispatching agent’s UUID and `spawn_reason="subagent"` |
| [Successor taking over](../guides/AGENT_SESSION_WALKTHROUGH.md#10-start-fresh-and-declare-the-handoff) after the previous process exits | `parent_agent_id` set to the predecessor’s UUID and `spawn_reason="explicit"` |

For an immediate handoff, have the outgoing agent [release its presence](../guides/AGENT_SESSION_WALKTHROUGH.md#8-exit-cleanly)
as it exits. Otherwise UNITARES may still see it as active and reject the parent link.

## Coordinate the change

1. If two agents work in parallel and [`file_claim` is available](../INTERFACE_CHANGELOG.md#390-2026-12-26),
   ask each to call [`file_claim(action="check")`](../dev/TOOL_REFERENCE.md#file_claim)
   with its own `client_session_id`. Omit `paths` to see claims across checkouts.
   One agent can claim the upload module and the other its tests. Use absolute
   paths and give a reason. Claims are advisory and match exact paths. If
   `claimed=false`, agree on who edits first. Each agent releases its own paths when done.
2. Once `test_upload_retry` finishes, ask the agent that ran it to call
   [`record_result`](../guides/AGENT_SESSION_WALKTHROUGH.md#6-grade-the-check-in-against-what-happened)
   with `outcome_type="test_passed"` or `"test_failed"` and `detail={"test_name":"test_upload_retry"}`.
3. If the user settles the issue and the decision is missing from shared memory,
   [record it with `store_finding`](../guides/AGENT_SESSION_WALKTHROUGH.md#4-record-what-a-later-process-would-search-for).
   Include what the user chose, what remains open and where to find the exchange.

See [when shared records helped in our T3 handoff tests](../public-site/decision-retrieval.md#searching-across-sessions).
