# Agent file claims: v0

**Status: step 1 (the server tool) shipped in #3730 on 2026-12-27; step 2 (the
plugin notices) is in review.** Design drafted 2026-12-26. The operator had expected file claims to
be a tool that any agent can call, and on this date reopened the question and
asked for a design. Later that day the operator approved building steps 1 and 2
of §7 as recommended in §9.

## 1. The need

An agent should be able to say "I am working on this file" so that other agents
find out before they change it. Before #3730 no MCP tool did that.

| | Edit lease (built) | `git surface claim` (operator tooling) | File claim (this design) |
|---|---|---|---|
| Taken by | The plugin, on each covered edit | An agent, from a shell | An agent, through MCP |
| Lasts | One edit | Hours | A piece of work |
| Names | A file | A PR, branch, file or subject | Files, with an optional work label |
| Reaches | Claude Code, Codex, Antigravity | One workstation's repositories | Any MCP agent on the server |

`scripts/dev/file_lease.py hold` can also keep edit leases on changed files for
a session, from a checkout of this repository.

**Evidence, reference deployment, 14 days to 2026-12-26.** The 10,040 edit
leases were held for a median of 0.14 s (p95 0.24 s), so they stop simultaneous
writes and say nothing about work in progress. Of 1,829 leased files, 17 were
edited by a second session within 60 minutes of the first, none of them in this
repository. The count cannot say which of those were conflicts and which were
planned handoffs. It misses shell edits, and it cannot separate worktrees. The
need is therefore plausible and, on this host, infrequent; the first version
should be small and should measure it.

## 2. Earlier decisions

- **BEAM verbs.** [BEAM verbs as contract capabilities](beam-verbs-as-contract-capabilities-v0.md)
  §11 deferred agent-facing lease verbs because exposing them would spread BEAM
  further. This proposal exposes none. Claims live in the governance server and
  its PostgreSQL, so they also work in the `uvx unitares` install, which has no
  BEAM. That deferral stands.
- **"Files are the wrong axis."** In dialectic `85fe66527881b9f0` (2026-08-19)
  the reviewer objected that duplicated work often spans different files, so a
  claim should name the work first and files second. The session ended without a
  resolution. The objection is right about duplicated work. This proposal
  addresses a narrower need, a file with a change in progress, and carries a
  `work` label from the start so that claims can be found by subject. It does
  not make that label exclusive: `git surface` already does that for
  single-writer surfaces, and two exclusive registries would disagree.
- **Worktrees.** [Worktree isolation](../archive/worktree-isolation-vs-lease-default.md)
  remains the way to keep parallel edits apart. Claims tell agents about each
  other; they do not isolate anything.

A claim cannot simply be a long edit lease. The plugin's lease holder is a UUID
derived for each tool call (`_expected_holder_uuid`, `scripts/file_lease_hook.py`
in the plugin), so an agent's long lease would block its own next edit. The
plugin also maps all worktrees of a repository to one surface, so it would block
agents given separate worktrees in order to work in parallel.

## 3. The tool

`file_claim`, an action router:

| Action | Arguments | Result |
|---|---|---|
| `claim` | `paths`, `reason`, optional `work`, `ttl_minutes`, `override` | All paths are claimed, or none, with each conflict's holder, reason and expiry. Repeating it extends the caller's own claims |
| `release` | `paths`, or `all=true` | Ends the caller's own claims |
| `check` | `paths` or `work`; neither lists all | Matching active claims |

- **A refusal is information, not a lock.** `override=true` with a reason ends
  the other claim and records who did it and why. A crashed or finished holder
  therefore never needs the operator.
- **Expiry** is 30 minutes by default and 4 hours at most.
- **Paths** are absolute, on the machine where the agent edits. The server
  compares text only, because in Docker it cannot see those files. Two spellings
  of one file (a symlink, or different case on macOS) can therefore both be
  claimed. The plugin resolves its host's paths before the call; other clients
  get text comparison, and the tool description says so.
- **Limits.** Files only; at most 50 paths per call. `reason` and `work` are
  length-limited and returned as quoted data, never as instructions.
- **An empty `check` says "no declared claims"** and that undeclared work is not
  shown. It never says a file is free.

**Identity.** The holder comes from the caller's identity and is never an
argument. Writes require a binding the caller itself presented
(`proof_origin == "caller_asserted"`); the ordinary
`requires_identity="required"` setting does not check that. The evidence must also
name one agent: a shared connection's `Mcp-Session-Id`, an `X-Client-Id` header
or an OAuth client can stand for several, so none of them counts. The bar is lower
than the signed attestation the BEAM document asks for, since a claim blocks no
edit. `check` without an identity needs `paths`, and returns only whether each
is claimed and until when. Listing, reasons and holders need an identity, since
paths and reasons describe private work.

## 4. Storage

One table, `core.file_claims`: id, path, holder UUID, client session, reason,
work, created, expires, released, release reason, overridden by. A partial unique
index covers unreleased paths. Inside one explicit transaction, a claim takes an
advisory lock per path in sorted order, reads `clock_timestamp()` after the last
lock (`now()` would predate the wait), ends expired rows, then extends or
inserts. Extend and release name the holder in the statement and report a row
that was no longer theirs.

The migration records itself in `core.schema_migrations`. On `uvx unitares` it
applies at startup; on other installs it is opt-in, and until it is applied the
tool answers that claims are not available.

## 5. The plugin: notices only

Before an edit, the hook asks for claims on that file and adds a notice of any
held by someone else, with holder, reason and expiry. **It never blocks an
edit.** Edit leases carry on unchanged. Hosts show such a notice beside the
edit's result, so the agent reads it after its first edit of that file. An agent
that wants to know sooner calls `check`.

Blocking is left out because the hook cannot reliably tell whose claim it sees:

- A subagent's edits run under its parent's session, so a subagent that claimed
  under its own UUID would be stopped by its own claim. A resumed or second
  identity has the same problem.
- Antigravity has no session-end hook, so its claims end only by release or
  expiry.
- The files that several sessions touch are often shared notes and ledgers,
  where stopping everyone for half an hour costs more than an overlap.

A wrong notice costs one line of text. The notice says "may be yours" when the
hook cannot establish its own identity.

Requirements for the hook:

- One short total deadline. The Codex edit hook has 6 s in all, and the lease
  batch may already use 3.5 s.
- It runs even when edit leases are switched off, with its own switch.
- An older server, a missing table, a refused call and a timeout each let the
  edit proceed. The first in a session says that claims could not be checked.
- The plugin adds `file_claim` to its identity injection, including calls made
  through `use_tool`.
- Hook reads stay out of `audit.tool_usage`. Agent calls count as ordinary use.
- Where a session-end hook exists, it releases that session's claims, not every
  claim under the agent's UUID.
- A subagent usually carries its driver's session. It releases files by name;
  `all=true` from a subagent is refused, and its own end releases nothing.

## 6. What it does and does not promise

Any MCP agent can claim, check and release. An agent that never checks, and has
no plugin, will not learn of a claim. Shell edits are not seen. Claims coordinate
cooperating agents on one server and are not access control.

Public wording, once built: "Any MCP agent can say which files it is working on.
The plugin tells an agent when it edits a file someone else has claimed." No public surface says this
before then.

## 7. Build order

1. Migration, tool and tests. Also a `tool_meta.py` record, a
   `pre_onboard_actions` entry for `check`, a stakes entry per action, `make
   docs`, `INTENT_MAP.md`, and a minor interface version.
2. Plugin: identity injection, path resolution, notices, session release, and
   one line at session start on when to claim.
3. After 30 days, read what happened: claims made, notices shown, overrides,
   and edits made after a notice.

Each step is its own PR. Blocking would be a new proposal. It would need notices
that were ignored and led to lost work, and a fix for each point in §5. A low
count is not grounds to remove the tool.

## 8. Acceptance

- Two agents claim one path at the same moment: exactly one succeeds.
- A batch with one conflict claims nothing.
- Without `override`, no agent can end or extend another's claim; with it, the
  record names both.
- An expired claim conflicts with nobody, with no cleanup process running.
- A symlink and its target, and two spellings by case, produce a notice through
  the plugin.
- A subagent, a resumed session and a second identity can each still edit files
  they claimed.
- With the server stopped, and with it accepting connections but never
  answering, edits proceed within the deadline.
- The server tests pass on the `uvx` install and on the full install.

## 9. Operator choices, approved 2026-12-26

| Choice | Approved |
|---|---|
| Build steps 1 and 2 | Yes, notices only |
| Show the tool in the first `tools/list` | Yes. An agent will not look for a tool it has not heard of |
| `git surface` | Keep it for PRs, branches and single-writer surfaces. Revisit once claims are in use |

## 10. Review record

Reviewed 2026-12-26 before the first commit, on an earlier draft that blocked
edits: three agents of the author's family (live facts, framing, fit with the
code) and one advisory consult each from OpenAI and Google models, given the
brief only.

| Claim in the earlier draft | Checked against | Result |
|---|---|---|
| Edit lease durations | `lease_plane.surface_leases` | Confirmed |
| Lease holder is not the agent's UUID | Plugin source; no holder matched `core.agents` | Confirmed |
| `uvx` install needs no BEAM | `src/local_install.py` | Confirmed from source; not run |
| A holder is never blocked by its own claim | Plugin identity injection | Refuted for subagents. Blocking removed |
| Session end releases claims on every host | Plugin hook manifests | Refuted for Antigravity. Expiry shortened |
| Migration is opt-in everywhere | `src/local_install.py` | Refuted for `uvx`. Corrected |
| The Antigravity hook knows its agent's UUID | Plugin source | Unchecked. The notice wording allows for it |

Both outside models advised a smaller version without blocking.
