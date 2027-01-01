# Changelog fragments

A pull request that changes something a release user can observe adds **one
new file** here instead of editing [`docs/CHANGELOG.md`](../CHANGELOG.md).
Release users are operators, MCP, REST and SDK clients, plugin and skill
users, and site readers. Agents working on this repository are not, so tests,
CI, contributor check tools, and design or study documents need
no entry. `is_internal()` in
[`scripts/ci/changelog_coverage.py`](../../scripts/ci/changelog_coverage.py)
decides: it names those paths (test directories included) and a few files a
publish or the site build reads from among them, and counts every other path,
`scripts/dev/` and `docs/operations/` included, as shipped. Every PR used to write into
the same `## [Unreleased]` subsection, so each merge conflicted every other
open PR with an entry, and resolving the conflict re-keyed its review. A new
file with a unique name cannot conflict, and a base merge never touches it.

## Format

Name the file `<section>-<slug>.md`, directly in this directory (not a
subdirectory): lowercase letters, digits and hyphens, for example
`fixed-lease-renewal-race.md`. The body is the entry exactly as
it would appear in the changelog, a markdown bullet with the PR reference
when you know it:

```markdown
- **scope:** what changed, for whom, and what it does not claim (#NNNN).
```

One file is one section. A change that belongs under two sections gets two
files. Do not add a heading; the file name chooses it.

## Sections

| Prefix | Lands under |
| --- | --- |
| `breaking` | `### Breaking` |
| `added` | `### Added` |
| `changed` | `### Changed` |
| `deprecated` | `### Deprecated` |
| `fixed` | `### Fixed` |
| `removed` | `### Removed` |
| `security` | `### Security` |
| `documentation` | `### Documentation` |
| `tests` | `### Tests` |
| `validation` | `### Validation` |

`python3 scripts/dev/changelog_assemble.py --check` validates the names and
bodies; the Release Seams workflow runs it on every PR.

## When a PR needs one

The Release Seams workflow's `PRs that change shipped paths add a changelog
entry` step (`scripts/ci/changelog_entry.py`) fails a pull request that
changes a shipped path without one of these:

- a new entry fragment, as above;
- for a follow-up, this PR's number (`#N`) added to the existing entry it
  continues;
- an exemption, below.

Release bookkeeping (a diff that changes `VERSION` or `PUBLISHED_VERSION`:
the release PR and the pin PR after promotion), a dependabot bump the release
gate excludes as inert, and a PR opened before the check landed are exempt.

## Exemptions

When a change touches a shipped path but nothing a release user can observe
changed, add `exempt-<slug>.md` whose body is one reason and one sentence:

```text
no-user-effect: the new test helper moves no installed file; only the suite imports it.
```

A revert of a change merged since the last release uses
`superseded #NNNN: <why>` and must delete every fragment that change added
(its entry or its exemption) in the same PR. Use a slug that
names your change, not a generic one, so two open PRs cannot collide. The
claim is in the diff for the reviewer, the check prints it beside the
shipped paths it covers, and the release gate lists each claim on a shipped
path, with its sentence, for the release review to rule on. Nothing writes an
exemption for you.

## At release

The release cut runs `python3 scripts/dev/changelog_assemble.py` as its first
step, before it writes the version header. That folds every fragment into
`## [Unreleased]` under its subsection, ordered by file name, and deletes the
fragments. Each exemption becomes a
`<!-- changelog-coverage-exempt: #N reason -->` line, with its sentence on a
comment line below, at the end of the section. This README is never folded
in. See
[`RELEASE_PROCESS.md`](../operations/RELEASE_PROCESS.md), step 2.
