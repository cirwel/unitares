- **Merge queue** now waits without spending `merge-retried` while failing
  check names are still pending on `master`, updates behind `UNSTABLE` PRs on
  repos without strict branch protection instead of rerunning stale heads,
  posts a notice when yielding on missing required checks, and bounds repeated
  `gh pr merge` failures per head with a notice naming GitHub's block (#3756).
