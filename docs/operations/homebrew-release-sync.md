# Homebrew release sync

The Homebrew tap is a separate release surface. A UNITARES source tag does not
become a tap update until the release asset, formula transition and installed
Apple Silicon acceptance have each been verified.

## Stable-release path

Two workflows carry a stable release to the tap, and no person approves either
one.

1. `.github/workflows/homebrew-release-sync.yml` runs for a published stable
   release, or by explicit dispatch at the tag for recovery. It runs the tag's
   own copy of the file and holds no secret. It checks out the exact tag,
   verifies that the workflow event's ref and SHA match that tag and commit, and
   creates `unitares-VERSION.tar.gz` with `git archive` and `gzip -n`. It signs a
   GitHub artifact attestation and verifies the fixed repository/workflow, tag,
   source and signer commit before uploading the archive, and only when the
   release has no asset by that name. An existing asset must be byte-identical
   and is never overwritten. A separate runner, with read-only tokens, runs the
   tap's offline release renderer and keeps its proposed patch, with the tap
   commit it was rendered on, as an artifact of the run. The renderer refuses to
   execute if the shared App key is visible from repository or organization
   secrets.
2. `.github/workflows/homebrew-tap-publish.yml` runs when that workflow
   completes. `workflow_run` always runs the default branch's copy of a file, so
   this is reviewed `master` code. Its `verify` job holds no secret. It requires
   the source run's tag to point at the run's commit and sit on `master`'s
   first-parent history, and to be the newest of the published stable releases
   tagged on that line, with every earlier one in its history. It requires a published, non-prerelease release page and an
   archive whose attestation names the tag workflow, the tag and that commit. It
   accepts an artifact holding only the patch and the tap commit, as regular
   files. Only then does the `publish` job enter the `homebrew-release-sync`
   environment and get the shared `unitares-agents` App key. It checks that the
   patch is the one `verify` read, mints a token scoped only to
   `cirwel/homebrew-unitares` with contents and pull-request writes, refuses a
   tap base that changed since rendering, and applies only the two formula files
   and `SOURCES.json` as regular files. Each formula's only `url`, `sha256`
   or `mirror` declarations must be exactly the verified archive URL and SHA-256,
   even when the patch is empty. It executes no tap scripts, and opens or updates
   the single `auto/homebrew-release-sync` draft PR. Only the first attempt of a
   publish run publishes.

Why this needs no approval: a tag on a commit that was never merged runs that
commit's copy of the first workflow, which could be anything. That copy holds
no secret, and the key is reachable only from `master`, so it never sees one.
The second workflow trusts the first one's output only once the tag's commit
is on `master`'s first-parent line, so the copy that ran was reviewed, and only
for the newest release, so an old release cannot be replayed or a new tag cut
from older history. The patch is the renderer's output and stays untrusted
data. The shared App remains a privileged credential across repositories:
anything that can merge to `master` can change these workflows, so `master`'s
branch protection is what guards the key, and these jobs do not isolate a
compromised workflow elsewhere that holds it. A tap-only App would narrow that.

Settings (one time):

- `homebrew-release-sync` environment: deployment branches limited to
  `master`, with no tag rule and no required reviewer. It holds
  `UNITARES_AGENT_APP_PRIVATE_KEY`, the App client ID variable and
  `UNITARES_HOMEBREW_RELEASE_SYNC_ARMED=true`. Keep the key out of repository
  and organization secret scope; otherwise the renderer refuses after source
  publication, leaving no tap PR.
- Repository variable `UNITARES_HOMEBREW_RELEASE_SYNC_ENABLED=true`. Both
  workflows fail closed without it, and the publisher also without the arming
  secret.

The source archive is published before the tap PR exists, so a failed or
refused publish leaves an attested asset and no PR.
That transition advances both `Formula/unitares.rb` and the release-coupled
`Formula/unitares-lease-plane.rb` from the same immutable asset.

The renderer accepts only the release-owned
`releases/download/TAG/unitares-VERSION.tar.gz` URL and a full commit plus
SHA-256. It refuses downgrades or missing tracked sources. The v3.5.0 embedded
DATA patch is removed only after the release tree contains the native updater,
service controller, setup/launch entry points and CLI update route. This makes
the removal depend on release contents rather than merely a new tag. The tap's
source manifest also names the reviewed upstream pull request that establishes
the backport floor. The workflow resolves that PR's actual squash-merge commit,
requires it to be an ancestor of the release commit, and refuses an open or
unmerged PR. File presence alone therefore cannot retire the temporary patch.

These two workflows never merge the tap PR or publish bottles. The tap's own
`release-merge.yml` merges it once the exact commit passes the tap's installed
acceptance run, with no reviewer: it rebuilds the change with the renderer on
the tap's `main`, requires the PR to be identical, and requires the formula's
Python lock to meet the release's declared requirements. If it refuses, it
comments on the tap PR, and an agent fixes the cause and gets that fix reviewed.

## Recovery and reruns

A full rerun ("Re-run all jobs") of `Homebrew release sync`, or a new dispatch
at the same tag, is idempotent: the archive must match, and the publisher
regenerates the draft branch from current tap `main`. The publisher reads the
artifact of the attempt that triggered it. If tap `main` advanced after
rendering, publication refuses until the release sync is rerun in full, which
renders the new base. Re-running `Homebrew tap publish` itself publishes
nothing: its `publish` job runs only on a first attempt, because a re-run would
reuse old checks. A different existing asset is a
hard failure and requires investigation. The tap also provides a protected
manual `release-sync.yml` recovery workflow using the same evidence contract.
Dispatch the upstream workflow at the release tag, for example
`gh workflow run homebrew-release-sync.yml --ref "$TAG" -f tag="$TAG"`.
That tag must contain the attesting workflow. Dispatching a newer workflow on
`master` while checking out an older tag cannot certify the older source context.
The tap recovery path refuses unsigned source archives; use a new release
containing the workflow rather than claiming retrospective provenance.

Apple Silicon bottle build and publication are separate protected workflows in
the tap. The build job can write attestations but cannot publish releases or
change branches. Publication verifies the fixed signer workflow, exact commit,
successful run and certificate run/attempt, plus every file in the signed
manifest, before minting its publication token. It publishes the four bottles
and dependency inventory/evidence as non-overwriting assets and opens another
draft PR. Billed macOS execution and asset publication remain explicit operator
actions. See the [consumer verification instructions](../install/HOMEBREW_SETUP.md).
Provenance establishes origin and integrity, not benign behavior or reproducibility.
