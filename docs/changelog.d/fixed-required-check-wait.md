- **Merge queue** now considers later PRs after six observations of missing
  or pending required checks on an unarmed PR. The waiting PR keeps its
  priority and must still pass every required check (#3887).
