# See the record, without installing anything

When several AI agents work on one project, UNITARES keeps a shared record of
who made each claim, what evidence agreed or disagreed, who objected, what
replaced the claim, and how things turned out. A later agent can read all of it
after the agent that did the work is gone.

This page follows one small incident through that record. An agent says a
service reload worked. An automated test shows it failed. A second agent
objects. The first agent records a correction that replaces its claim. Then a
brand-new agent, with none of this in memory, rebuilds the whole story from the
record alone.

## 1. A process makes a claim

Process `{{facts.writer_process_id}}`, acting for `{{facts.writer_principal_id}}`
(`identity-writer`), records a finding (`finding-original`):

> {{facts.original_claim}}

The record binds the finding to the process that wrote it (an
`{{relation.authored}}` link), so the claim stays attributed to its author
across sessions and runtimes.

## 2. The evidence disagrees

A deterministic smoke test runs afterwards and records its result
(`outcome-evidence`):

> {{facts.deterministic_evidence}}

The evidence is linked to the claim it contradicts
(`{{relation.contradicts}}`), and the outcome (`{{facts.outcome}}`) grades the
claim (`{{relation.grades}}`). The original claim and the contradicting test
result sit side by side in the record.

## 3. A reviewer challenges it

Process `{{facts.reviewer_process_id}}` raises a structured objection on the
claim (`review-challenge`):

> {{facts.challenge}}

The challenge is attached directly to the claim (`{{relation.challenged}}`), so
any process reading the claim later sees the objection with it.

## 4. A correction replaces it

The writer records what actually happened (`finding-correction`):

> {{facts.correction}}

The correction `{{relation.supersedes}}` the original claim. The original
finding is not deleted or silently overwritten: it stays in the record, marked
as superseded, and points forward to the correction that replaced it.

## 5. A successor reconstructs the chain

A new process starts with none of this in its context window. Querying the
record, it recovers each piece of the incident from its typed record:

{{questions_table}}

## Working with Git, GitHub, and handoff notes

UNITARES works alongside repository history, pull requests, and session handoff
notes. A finding can cite a commit, PR, test log, or handoff document, giving
every connected runtime (Claude Code, Codex, Antigravity, Hermes Agent, or any
MCP client) one shared place to check earlier conclusions, open review
objections, and what replaced what before acting.

Every quoted fact, record ID, and link relation on this page is rendered at
build time from [`tests/accountability_journey/incident-v0.json`]({fixture_blob}),
the fixture verified in CI by the [accountability-journey test]({result_blob}).
For measured deployment results and evaluation scope, see
[Evidence and limits]({evidence_blob}).

## Try it yourself

Add `uvx unitares` as a local (stdio) MCP server command in any MCP client, or
register it from a supported CLI (`agy mcp add unitares -- uvx unitares`,
`claude mcp add --scope user unitares -- uvx unitares`, or
`codex mcp add unitares -- uvx unitares`) — see the
[install section](https://github.com/cirwel/unitares#install) for one-command
local setup and [On a server](../manual/02-install.md#on-a-server) for Docker
deployment. The [captured two-process walkthrough]({walkthrough_blob}) shows
the exact MCP calls and live server responses across two agent sessions.
