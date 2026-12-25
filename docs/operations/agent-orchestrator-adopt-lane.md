# The agent orchestrator's PR adoption lane (`adopt.codex`)

An adoption finishes another agent's stuck pull request. A pull request that
was approved for the merge queue and then stalled (its base moved, it
conflicts, or a required check fails) is handed to a model that merges the
base, fixes that one blocker and commits. The lane exists so that such a pull
request does not wait for its author's session to return.

The work is split in two, and this repository holds only one half:

- **The broker** lives in the fleet's operations repository, not here. It
  picks the pull request, keeps a mirror of the repository, builds a run
  directory, asks the orchestrator for a run, and afterwards decides by
  deterministic rules of its own whether the run's commits are pushed. It
  holds the only write path to GitHub.
- **The adopt lane** is here: one launch profile of the agent orchestrator,
  the client it runs (`src/mcp_handlers/support/adopt_lane_client.py`) and
  the fixed brief the model is given (`docs/operations/adopt-lane-brief.md`).
  It runs the model with no credentials and no network.

**The lane never reads, writes or runs git in a checkout of the operator's.**
Everything it touches is under the broker's state directory (`<state>`,
`~/.local/state/cirwel/pr-adopt` as deployed): the run directory, and the
mirror's `objects`, read-only. An earlier design had the model work in a
linked worktree of the operator's repository; this one shares nothing with
it.

**The broker is the control.** Everything this lane does to keep the model in
bounds is defence in depth in front of it. Whether anything reaches GitHub is
decided by the broker's checks on the bundle the run hands back, not by the
model behaving or by the guardrails below holding.

**The lane is unused until the fleet broker is enabled.** The profile is not
generated unless the setting under *Operating it* is given, and nothing in
this repository starts an adoption.

## The run directory

The broker creates `<state>/runs/<run>/` and deletes it. Inside it the names
are fixed:

| Name | Made by | What it is |
|---|---|---|
| `facts.json` | broker | the pull request's facts, with `"schema": "cirwel.pr_adopt_facts.v1"`; its CI log tails are untrusted text |
| `repo/` | broker | a standalone repository: the branch `work` at the pull request's head, `refs/remotes/origin/<base>` at the base, no remotes, and one alternate, the mirror's `objects` |
| `bin/` | client | the `git`, `gh` and runner shims, and codex's final message; refused if it already exists |
| `work/` | client | the run's private scratch, with `TMPDIR` inside it; refused if it already exists |
| `out.bundle` | client | the run's commits, when the model reported `fixed` |
| `result.json` | client | the result |
| `verify.git/` | broker | the broker's own; the client never touches it |

The mirror is `<state>/mirrors/<owner>/<repo>.git`, bare, and holds only what
GitHub has.

## What the profile fixes

| Setting | Source | Meaning |
|---|---|---|
| `ADOPT_BACKEND` | the profile's name | `codex`. There is no claude profile and no agy profile (see *Why there is no agy lane*); the client refuses any other backend. |
| `ADOPT_CLI` | the CLI the generator found (`UNITARES_CODEX_CLI` override) | the CLI run, by its symlink path; it must be installed under a system directory (Homebrew's, say), not under the home directory |
| `ADOPT_STATE_DIR` | `--adopt-state-dir` (`AGENT_ORCHESTRATOR_PROFILES_ADOPT_STATE_DIR`) | the broker's state directory; never `/`, the home directory or a parent of it |
| `ADOPT_BRIEF` | fixed: `docs/operations/adopt-lane-brief.md` in the deployment tree | the brief, read when the run starts; refused if group- or world-writable |
| `max_runtime_ms` | fixed, 1 800 000 | the orchestrator kills the whole process tree at thirty minutes; the client stops the CLI at 1 700 s so the bundle and the result are written first |
| `max_concurrent` / `max_per_hour` | fixed, 1 / 4 | one adoption at a time, four an hour |
| `lineage` | `none` | the request carries none |

The profile is omitted without the setting. A request fills three variables,
each checked against a pattern by the orchestrator and again by the client,
and carries no free text:

| Variable | Accepted |
|---|---|
| `ADOPT_RUN_DIR` | `<ADOPT_STATE_DIR>/runs/[A-Za-z0-9._-]+` |
| `ADOPT_BASE_REF` | `origin/[A-Za-z0-9._/-]+` |
| `ADOPT_BLOCKER` | `conflict`, `behind` or `failing_check` |

## What the client does

`src/mcp_handlers/support/adopt_lane_client.py`, run with `python -I`:

1. **Refuses what it does not recognise.** Every check below that fails ends
   the same way, before the model starts: exit 2 and an `error` result with a
   one-line reason. Nothing is worked around. The one exception is the first
   check: with no valid run directory there is nowhere checked to write a
   result, so that refusal is exit 2 and a line on standard error only.
   - `ADOPT_RUN_DIR` must be `<state>/runs/<name>` as written and still be
     that directory once symlinks are resolved.
   - It must hold `facts.json` and no `out.bundle`, `bin/` or `work/`.
   - `repo/` must be a standalone repository (not a linked worktree) on the
     branch `work` with a clean tree and no remotes, with exactly one
     alternate, a real directory under `<state>/mirrors/`; `ADOPT_BASE_REF`
     must resolve in it. The alternates file is read and checked before any
     git command runs there.
   - `HOME` must be this user's home directory as the account database has
     it; `CODEX_HOME`, when set, must be under it.
   - codex, git and a `python3` (for the git shim) must each be installed,
     after symlinks are resolved, under one of the system directories listed
     below; git and python are looked for only in the `PATH` entries that are
     themselves under those directories.
   - The run directory and the mirror may not sit under a denied directory
     (see *What a run can write and read*).
   - There must be no administrator codex configuration, and `codex sandbox`
     under the run's own overrides must pass four probes: write a file inside
     `repo/`; fail to write one in the run directory, outside the write set;
     fail to read a canary the client makes for the purpose in the state
     directory, which no grant covers; and read `facts.json`. Any other
     outcome is a refusal, and the probe's files are removed either way.
2. **Builds the prompt:** the brief, then the repository, the branch, the
   base ref, the blocker and the facts file's path. Nothing else.
3. **Builds the child environment** from an allowlist
   (`claude_cli_client.ENV_ALLOWLIST`), less anything named like a
   credential: the orchestrator's bearer, `GH_*`, `GITHUB_*` and GitHub App
   variables, provider API keys, `SSH_AUTH_SOCK`, `XDG_RUNTIME_DIR`, and any
   name holding `TOKEN`, `SECRET`, `PASSWORD`, `PASSWD`, `CREDENTIAL`, `KEY`
   or `BEARER`, in either case (the only names with `KEY` that pass are the
   numbered `GIT_CONFIG_KEY_<n>` the client sets itself). Git gets
   `GIT_CONFIG_GLOBAL=/dev/null`, `GIT_CONFIG_NOSYSTEM=1`,
   `GIT_TERMINAL_PROMPT=0` and, through `GIT_CONFIG_COUNT`, a fixed
   configuration with no gc, maintenance, commit graph, reverse index or
   multi-pack index, and commits as the name and address the operator's git
   configuration holds. The same variables are in codex's
   `shell_environment_policy.set`, so the commands the model runs see them.
4. **Puts shims first on `PATH`** (`bin/`): `gh` and `unitares-github` exit 3
   ("the broker publishes"); `git` refuses `push`, `send-pack` and
   `http-push`, refuses any call that defines an alias on the command line,
   refuses a configured alias (looked up with the call's own `-C` and
   `--git-dir`), drops git configuration found in the environment and
   imposes the fixed set, and hands every other subcommand to the real
   `git`, whose path is written into the shim.
5. **Runs codex** as `codex exec --ignore-user-config --ephemeral --json
   --color never -c <overrides> --model <model> -C <run>/repo
   --output-last-message <run>/bin/last-message.txt -`, with the prompt on
   standard input. The overrides select a fresh permission profile (below),
   `approval_policy="never"`, `project_doc_max_bytes=0`, an allow-list of
   variables for commands, and hooks, plugins, apps and browser off. The
   model is the one the operator's codex configuration names, else
   `gpt-6.1-sol`.
6. **Stops the CLI** at its own deadline (1 700 s), then kills what it left
   running: its process group, any process still in its session, any whose
   command line names `work/`, and any whose executable or working directory
   is inside `repo/` or `work/`. It never kills a process that existed before
   the CLI was launched, and reads no process's environment. Best effort: a
   process that started a session of its own and left both directories is not
   found.
7. **Runs no git in `repo/` outside the sandbox once the model has started.**
   The model may write all of that repository, its configuration included,
   so any git command there could run what the model configured. When the
   model reported `fixed`, the client runs one more command inside the same
   sandbox profile, `git bundle create - refs/heads/work ^<start_head>
   ^<base sha> --`, and captures its standard output into `out.bundle`, with
   a cap of 50 MB and 60 seconds. Both exclusions are the commit ids read
   before the run, never names: the model could move what a name means. The
   branch is named in full and the revisions end with `--`, so a tag or a
   file called `work` changes nothing.
   Over either cap, a non-zero exit or no output means no bundle. No bundle
   is made for any other report.
8. **Writes `result.json`** atomically.

## What a run can write and read

The permission profile starts from nothing readable (`":root" = "deny"`) plus
codex's own minimal runtime set (`":minimal"`).

**Write:** `<run>/repo` (all of it, `.git` included) and `<run>/work`.
Nothing else: not `result.json`, `out.bundle`, `bin/` or the mirror.

**Read**, beyond what it may write, is a fixed list:

| Readable | Why |
|---|---|
| `/usr`, `/bin`, `/sbin`, `/System` (and `/lib`, `/lib64` where they exist) | the system's programs and libraries |
| `/Library` | installed frameworks and developer tools: the python.org interpreter and its site-packages, the command line tools |
| `/opt/homebrew` | codex, git, the Erlang and Elixir toolchain, node |
| `/etc`, `/private/etc` | resolver, certificates, time zone |
| `/dev` | devices |
| the mirror's `objects` directory | the objects `repo/` borrows; only what GitHub has |
| `<run>/facts.json` | the run's input |
| `<run>/bin` | the shims |

Nothing is added to that list for any program, and there is no read grant
anywhere under the home directory except the run directory's own files and
the mirror's `objects`. codex, git and the shim's python must be installed
under those system directories or the run is refused. Any other tool
(`node`, `mix`, a second python) is there for the run if it is installed
under them and is not if it lives under the home directory, a version
manager's tree included; the brief tells the model to stop when a tool it
needs is missing. The `PATH` the model's commands get is the shim directory
followed by the entries of the client's `PATH` that are under those system
directories, and nothing else. The brief is not readable to the run: its text
is in the prompt. No package cache is granted.

So other repositories, `~/.local/state` apart from the run's own paths (the
orchestrator's node cookie is under it), `~/.config`, `~/.codex`,
`~/Library`, shell startup files and everything else under the home
directory are out of reach.

Under that sits a second layer of explicit denials, which outrank every
grant: `~/.ssh`, `~/.gnupg`, `~/.netrc`, `~/.git-credentials`, `~/.config`,
`~/.aws`, `~/.codex`, `~/.claude`, `~/.docker`, `~/.kube`,
`~/.local/state/unitares`, `~/.local/share/keyrings`, `~/Library/Keychains`,
`~/Library/Application Support`, `~/Library/Cookies` (each as written, under
the home directory's real path, and where it resolves through symlinks);
`ssh/`, `sudoers`, `sudoers.d/`, `master.passwd` and `shadow` in `/etc`; and
the shared temporary directories (`/tmp`, `/var/tmp`); and the directory
codex keeps its login in (`CODEX_HOME`, by the name given and by its real
path, wherever under the home directory it is). There are no exceptions: a run that needs a path under one of these is refused (`needed
path under a denied directory: <which> is under <entry>`).

Commands have no network. Inside the sandbox the login keychain is not usable
either: `git credential-osxkeychain get` fails and a keychain item found
outside is not found inside (checked under the real `codex sandbox`).

## The result file

```json
{"schema": "cirwel.pr_adopt_result.v2",
 "status": "fixed | no_change_needed | stopped | error | rate_limited",
 "reason": "one line, at most 300 characters",
 "attempts": 0,
 "model": "the model id run",
 "family": "openai",
 "start_head": "the head of work before the run",
 "base_sha": "the commit ADOPT_BASE_REF named before the run"}
```

The client writes it, never the model, and the model cannot: the file is
outside what a run may write. `status` comes from the `ADOPT_RESULT:` line
the brief asks the model to print last, with these corrections:

- no such line in the final message: `error`;
- `fixed`, but there is no bundle (nothing was committed, or the bundle
  command failed or went over a cap): `error`;
- the client's deadline: `error`;
- the CLI failed within 30 seconds with a usage-limit or quota message:
  `rate_limited`;
- a refused request, a failed confinement check or an exception in the
  client: `error`, with the reason.

It is written on every exit path the client survives, SIGTERM and SIGINT
included. Two cases leave no file, and the broker reads a missing file as
`error`: a request whose `ADOPT_RUN_DIR` fails validation (there is nowhere
checked to write), and a stop through the orchestrator
(`DELETE /v1/executions/:id` or its own `max_runtime_ms`), which is a SIGKILL
of the whole tree.

Exit statuses: 0 when the model reported a result; 2 for a run refused
before the model started (always with an `error` result, except for an
invalid `ADOPT_RUN_DIR` as above); 1 for a run that started and ended in
`error`; 75 for `rate_limited`; 124 at the deadline.

## The bundle

`out.bundle` is what `git bundle create - refs/heads/work ^<start_head>
^<base sha> --` writes: a v2 bundle with one ref, `refs/heads/work`. Its prerequisites are at
most those two commits: `start_head` and, when the run merged the base,
`base_sha`. Both are in the mirror. The broker fetches
the bundle into a repository of its own with the mirror as alternate and
checks everything there; nothing in the bundle is trusted here.

## What the caller must do

The client has no pull request metadata, by design: no body, no comments, no
author data reaches it or the model. These are therefore the broker's, and
this lane relies on them:

- **An adoption route already met.** The lane and its brief assert no
  authority of their own. The broker starts a run only for a pull request
  that has already met an adoption route in the house rules: the queue's
  rule for an `approved-to-merge` pull request stuck for at least twelve
  hours with no activity, applied without a per-request instruction under
  the operator's standing grant of 2026-12-04. It says so by writing the
  facts file with `"schema": "cirwel.pr_adopt_facts.v1"`; the brief tells the
  model to stop when the facts file does not carry it.
- **Author family on sensitive paths.** A pull request that touches a path in
  `scripts/dev/review_policy.json` `second_family_paths` must keep all its
  committers in one model family, and a merge of the base is a commit. The
  broker must not launch the lane when its family (`openai`) is not already
  an author family on such a pull request, and refuses that push as well.
  Nothing in this repository checks it.
- **Everything about the bundle.** Its header, its topology (the brief asks
  for at most one merge of the base and one commit after it), its size and
  its content are the broker's to check before it pushes one exact commit.
- **A fresh run directory for every run**, removed afterwards.

## What this does not bound

- The shims are guardrails, not a boundary: a command can call the real
  `git` by its path. What stops a push is that the child holds no credential
  and that its commands have no network.
- codex ignores project instruction files but still sees the repository's
  skills. The pull request's content is therefore able to steer its adopter;
  the broker's rules, not the brief, are what bound the outcome.
- The read set includes everything installed under the system directories
  and Homebrew, and all of the mirror's objects (every branch GitHub has,
  nothing GitHub does not).
- Commands have no network, so a test that needs a database or another local
  service fails; the brief tells the model to say so and stop.

## Why there is no agy lane

An agy profile was built and then removed before this lane was first used.
agy keeps its subscription login in the macOS login keychain, so a run needs
that keychain, and its commands need network access to reach the model. The
operator's GitHub credential can live in the same keychain. A run steered by
a pull request's content could therefore read that credential and publish
outside the broker, and no sandbox profile separates "agy's own token" from
"everything else in the keychain". codex has neither need: its commands run
with no network and cannot use the keychain.

Adding an agy lane needs a credential store that holds only agy's own token
(a dedicated keychain or account that carries nothing else), so that what
the run can reach is worth nothing beyond the run. Until then the generator
writes no agy profile and the client refuses `ADOPT_BACKEND=agy`.

## Operating it

The profiles file is written by `scripts/ops/orchestrator-profiles.py`, which
the orchestrator's `elixir/agent_orchestrator/scripts/start.sh` runs before
boot when `AGENT_ORCHESTRATOR_PROFILES_GENERATE=1`. To add the adoption lane,
set this beside the existing profile settings and restart the orchestrator
the usual way:

```sh
AGENT_ORCHESTRATOR_PROFILES_FILE=...            # already required for any profile
AGENT_ORCHESTRATOR_PROFILES_GENERATE=1
AGENT_ORCHESTRATOR_PROFILES_ADOPT_STATE_DIR=/path/to/state/pr-adopt
```

The same thing by hand, from the deployment tree (never a worktree agents
edit), keeping every option the file was last generated with:

```sh
python3 -I scripts/ops/orchestrator-profiles.py --out "$AGENT_ORCHESTRATOR_PROFILES_FILE" \
  ...existing options... \
  --adopt-state-dir /path/to/state/pr-adopt
```

Each write records its inputs beside the file (`<file>.inputs.json`), the
orchestrator re-reads the file when its digest changes, and
`python3 -I scripts/ops/orchestrator-profiles.py --replay <file>.inputs.json
--check` reports whether the file is current (the doctor's
`orchestrator_profiles` check). The orchestrator regenerates the file every
minute from the recorded inputs and refuses profile spawns while it is stale.

A run is started by the broker, with an idempotency key naming the pull
request and its head:

```sh
curl -s -X POST http://127.0.0.1:8789/v1/agents \
  -H "Authorization: Bearer ${AGENT_ORCHESTRATOR_WRITE_BEARER_TOKEN:-$AGENT_ORCHESTRATOR_BEARER_TOKEN}" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: adopt:<owner>/<repo>#<pr>@<head sha>" \
  -d '{"profile": "adopt.codex",
       "vars": {"ADOPT_RUN_DIR": "/path/to/state/pr-adopt/runs/<run>",
                "ADOPT_BASE_REF": "origin/<base>",
                "ADOPT_BLOCKER": "behind"},
       "max_runtime_ms": 1800000}'
```

The profile is marked `write_capable`, so with
`AGENT_ORCHESTRATOR_WRITE_BEARER_TOKEN` set in the orchestrator the broker
must present that token, on this request and on the ones that read, list
or stop the run; without it the shared bearer does all of these, as
before ([the write token](agent-orchestrator-build-lane.md#the-write-token)).

The orchestrator's bearer is held by the broker and never reaches the child.
`POST /v1/executions/:id/await` clamps its timeout to 120 s and a finished
result is retained for five minutes, so a run is followed by
`GET /v1/executions` (live ids) and the result file, not by awaiting.
