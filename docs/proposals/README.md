# Proposals and decision history

Start with the [product definition](../PRODUCT_DEFINITION.md),
[architecture](../UNIFIED_ARCHITECTURE.md), [interface](../INTERFACE_CONTRACT.md),
and [evidence and limits](../EVIDENCE_AND_LIMITS.md) for the current system.
This directory holds the research and engineering record behind it.

## Choose a reading path

| You need | Start here |
|---|---|
| Current designs, open decisions, and operative contracts | [Current proposals and contracts](active/README.md) |
| Frozen experiments, registered protocols, and stop rules | [Registered protocols](registered/README.md) |
| Completed work, parked ideas, negative results, and historical decisions | [Proposal archive](archive/README.md) |

Each document's body states its own status and is authoritative. Folder placement
expresses a reading purpose; it changes no decision, authorization, registration,
or scientific result. Current contracts stay in `active/` even when an
implementation is Built. The archive includes Parked questions that may resume.

## Dispositions

Each index row carries a tag. A tag is a dated reading of the document's own
status line, and rows were read on different dates: the first reading was on
2026-09-03, the last full re-read on **2026-11-23**, and the Active rows were
re-read on **2026-12-24**. A row that no re-read flagged keeps its earlier
reading. The earlier passes are in this file's git history. Tags are not a work queue or permission to build: an Active row can
be blocked or already partly built. Read the body and its linked implementation
before choosing work.

| Tag | Meaning in the index |
|---|---|
| **Built** | The status says shipped, implemented, landed, or wired, in whole or part. Dormant means built but flag-off or unwired; partial means a named phase shipped. |
| **Registered** | A frozen or pre-registered protocol. Its stop rule binds the analyst and is never re-run, refreshed, or weakened. |
| **Active** | Design or measurement work touched in the 30 days before its reading, or named by a signed gate as in progress. This was a chosen sorting rule. |
| **Parked** | Design-only or deferred by its status, untouched for 30 days at its reading, with nothing in flight waiting on it. The row retains its recorded date. |
| **Closed** | A recorded decision, refutation, superseded draft, negative result, or dated record retained as provenance. |

Current counts:
Built 54 · Registered 8 · Active 6 · Parked 39 · Closed 38

The counts cover the tagged entries across all three indexes and are checked
mechanically; the tags remain a dated reading. A protocol that registers at
merge is tagged Registered from its merge commit, even where the body keeps its
DRAFT header.

`scripts/dev/check_proposals_index.py` checks recursive coverage, one row per
document, links, status fields and count arithmetic. It does not judge readiness,
re-tag work, or turn archival into a decision about value.
`scripts/dev/check_proposals_length.py` caps `active/` documents at 800 lines,
with a shrink-only baseline for the few already longer. It checks length only.
The 800-line threshold is an operator choice (2026-09-24, adopted from a
documentation-size audit); changing it is an operator decision, not a
maintenance edit.

## Working on a proposal

The live lease-plane and BEAM contracts remain single-writer surfaces under
[`AGENTS.md`](../../AGENTS.md). Check open PRs and claim the surface before editing.
Preserve registered instruments and their authorization boundaries.

The [migration record](../dev/proposals-layout-2347.md) lists the documents
that kept their original paths when this directory was split into three
(locators, digest-bound protocols, and paths cited by historical migrations and
frozen evidence) and why. `resolved/` holds only a compatibility pointer.
