- **Merge queue** now pins an `approved-to-merge` or `ready-when-validated`
  label it first sees after the 15-minute window when GitHub's record shows
  the PR's head has not changed since the label went on, so a queue outage
  no longer strands those PRs.
