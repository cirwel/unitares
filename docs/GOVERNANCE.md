# Project Governance

UNITARES is currently a solo-maintained open-source research project. Kenny Wang
([@cirwel](https://github.com/cirwel)) is the maintainer and release authority.
That ownership model is explicit so users can evaluate the project's bus factor
and support expectations without guessing.

## Decisions

- Bugs, proposals, and evidence gaps are tracked in public issues.
- Material changes land through pull requests with automated checks.
- Deployed behavior, research targets, and historical proposals are documented
  as separate categories.
- Decisions prefer reproducible evidence, compatibility, and a smaller public
  contract over feature count.
- Agents hold delegated authority to land validated pull requests — including
  governance-sensitive changes — through the merge queue (or directly where the
  queue does not arm one) once CI is green and required independent
  model-family review passes (`AGENTS.md`,
  [GitHub workflow conventions](operations/github-workflow-conventions.md)).
- The maintainer holds release authority, merge-queue veto power (removing
  `approved-to-merge`), and reserved operator decisions (stop rules, spending,
  external commitments, dismissing security findings, reviewer-family waivers
  on `second_family_paths`, and changing the delegation table). Non-obvious
  rationale is recorded in the PR, issue, or proposal that carried the work.

Technical disagreement and negative results are welcome. Participation is
governed by [CODE_OF_CONDUCT.md](../.github/CODE_OF_CONDUCT.md), and security reports follow
[SECURITY.md](../.github/SECURITY.md).

## Contributions and maintainership

Open an issue before a substantial contribution; see
[CONTRIBUTING.md](../.github/CONTRIBUTING.md). Sustained contributors may be granted triage
or maintenance responsibility after demonstrating sound review judgment,
respect for compatibility and security boundaries, and reliable follow-through.

[`CODEOWNERS`](../.github/CODEOWNERS) records current ownership. A second maintainer would be added there
before branch protection requires an external human approval; automated
non-author model-family diff review (`scripts/dev/review_gate.py`) serves as a
structural check and does not substitute for human maintainership.

## Releases and project direction

The [roadmap](ROADMAP.md) describes current priorities without promising dates.
The [release process](operations/RELEASE_PROCESS.md) defines version,
artifact, and provenance checks. Release notes and the changelog are the record
of shipped behavior; proposals are not commitments.
