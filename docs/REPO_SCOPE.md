# Repo Scope

**unitares is user- and agent-agnostic.** It is the MCP-native governance Core,
not an operator's personal workspace and not a vendor-specific project. What
lives here must work for any maintainer running any agent (or none) against the
public MCP, REST, and SDK contracts.

This boundary covers the **whole repository**, including `agents/`, operations
tools, docs, examples, and config templates. A directory outside a guard's scan
roots is not exempt. Live deployment manifests, schedules, and workstation
procedures belong in a separate deployment repo (e.g. `fleet-ops`).

Keep project authorship, contributor policy, dated empirical records, and
scientific provenance intact. Illustrative configuration should use synthetic
residents and explicit deployment inputs.

## Out of scope — do not commit here

- **Career / personal artifacts** — resumes, cover letters, job-application
  materials, or employer-specific portfolio demos live outside the repo.
- **Per-vendor agent/tool config** — `.claude/`, `.codex/`, `.cursor/`, etc.
  are machine-local state. The guard refuses tracked files under them and never
  lets `.gitignore` whitelist them back in.
- **Per-vendor attribution conventions** — settings that strip or rewrite
  commit/PR attribution for one vendor belong in local user config or the
  vendor's adapter plugin repo, not here.
- **Personal contact info** — use the project's public contact surfaces only.
  In changed files the guard flags personal webmail addresses (Gmail/Googlemail,
  Yahoo, Hotmail, Outlook, Live, iCloud, Proton/ProtonMail at `.com` or `.me`).
  Use `user@example.com` in examples.
- **Machine-absolute home paths** — `/Users/<name>/...` works only on one
  account; use `~`, `$HOME`, an env var, or a repo-relative path. The guard
  flags `/Users/<name>/...` in changed files (case-sensitive) and PR bodies
  (case-insensitive) except placeholders: a single letter, `you`, `me`, `user`,
  `username`, `name`, `alice`, `bob`, `example`, `test`, `testuser`, `foo`,
  `runner`, `operator`, `op`, `someone`, and `Shared` (as well as templates
  like `/Users/<name>` or `/Users/$USER`).
- **Chat-session / AI-deliberation register** — docs, comments, and PR
  descriptions must read as product engineering, not chat logs or review
  scratchpads. The guard flags, in changed files and in PR bodies:
  second-person address of the operator (`per your guidance`, `your overlay`,
  `you flagged`, `questions for Kenny`), and exposed AI-review process
  (`council pass`, `council fold`, `live-verifier`, and, in files only,
  `three-lane council`). It deliberately does **not** flag the real product
  vocabulary `operator`, `council`, or `dialectic`, and does not scan
  gitignored runtime/session data. In files it also flags cited harness-memory
  filenames (`feedback_*.md`, `project_*.md`); cite the repo artifact or KG
  entry instead. A PR discussing these patterns can bypass the PR-body register
  check with `<!-- scope-guard: allow-register -->`; the PR-body home-path
  check always runs.

## Metered model-cloud dependencies

Core must run free and self-hosted (`CLAUDE.md` → *Execution-cost policy*);
metered model APIs are opt-in, off-by-default backends only. In changed files
the guard flags forced paid dependencies: `anthropics/claude-code-action` in
`.github/workflows/`, `import`/`from anthropic` without local fallback, and
hardcoded `api.openai.com` / `api.anthropic.com` endpoints. Config-driven
`base_url` overrides, the `openai` client (also used for local Ollama), and
orchestrator `claude` CLI spawning are allowed. Register deliberate opt-in
metered backends in `scripts/dev/repo-scope-allow.txt`.

## Enforcement

`scripts/dev/check-repo-scope.sh` enforces these rules in two places:

- **Pre-commit hook** (`scripts/ops/install_git_hooks.sh`) for local feedback.
- **`.github/workflows/repo-scope.yml`** in CI, covering changed files plus PR
  bodies (for machine-absolute home paths and chat register). Session links
  (`claude.ai/code/session`, `Claude-Session:`) are not checked or rewritten by
  CI.

For genuine exceptions, prefer moving the file out; otherwise add its path to
`scripts/dev/repo-scope-allow.txt`.
