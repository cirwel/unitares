# The agent orchestrator's PR adoption lane (`adopt.codex`)

An adoption finishes another agent's stuck pull request. A pull request that
was approved for the merge queue and then stalled (its base moved, it
conflicts, or a required check fails) is handed to a model that merges the
base, fixes that one blocker and commits, in a worktree prepared for it. The
lane exists so that such a pull request does not wait for its author's session
to return.

The work is split in two, and this repository holds only one half:

- **The dispatcher and broker** live in the fleet's operations repository,
  not here. The dispatcher picks the pull request, prepares the worktree and
  the facts file, and asks the orchestrator for a run. The broker reads the
  result afterwards and decides, by deterministic rules of its own, whether
  the commits are pushed. It holds the only write path to GitHub.
- **The adopt lane** is here: one launch profile of the agent orchestrator,
  the client it runs (`src/mcp_handlers/support/adopt_lane_client.py`) and
  the fixed brief the model is given (`docs/operations/adopt-lane-brief.md`).
  It runs the model with no credentials and local git only.

**The broker is the control.** Everything this lane does to keep the model in
bounds is defence in depth in front of it. Whether anything reaches GitHub is
decided by the broker's rules (the branch only moved forward, the change is
small, no reserved path was touched, the pull request is still approved and
unchanged upstream), not by the model behaving or by the guardrails below
holding.

**The lane is unused until the fleet dispatcher is enabled.** The profile
is not generated unless the two settings under *Operating it* are given, and
nothing in this repository starts an adoption.

## What the profile fixes

| Setting | Source | Meaning |
|---|---|---|
| `ADOPT_BACKEND` | the profile's name | `codex`. There is no claude profile and no agy profile (see *Why there is no agy lane*); the client refuses any other backend. |
| `ADOPT_CLI` | the CLI the generator found (`UNITARES_CODEX_CLI` override) | the CLI run, by its symlink path |
| `ADOPT_ROOT` | `--adopt-root` (`AGENT_ORCHESTRATOR_PROFILES_ADOPT_ROOT`) | the directory adoption worktrees sit directly under; never `/`, the home directory or a parent of it |
| `ADOPT_STATE_DIR` | `--adopt-state-dir` (`AGENT_ORCHESTRATOR_PROFILES_ADOPT_STATE_DIR`) | the dispatcher's state directory; each run's facts and result files sit under its `runs/` |
| `ADOPT_BRIEF` | fixed: `docs/operations/adopt-lane-brief.md` in the deployment tree | the brief, read when the run starts; refused if group- or world-writable |
| `max_runtime_ms` | fixed, 1 800 000 | the orchestrator kills the whole process tree at thirty minutes; the client stops the CLI at 1 700 s so its result file is written first |
| `max_concurrent` / `max_per_hour` | fixed, 1 / 4 | one adoption at a time, four an hour. The orchestrator counts each profile by itself and has no limit shared between profiles, so if another adoption profile is ever added, a limit across them is the dispatcher's to keep |
| `lineage` | `none` | the request carries none |

The profile is omitted without the two settings. One without the other,
or a root that is named but missing, is an error from the generator, not a
silent omission: the doctor's `orchestrator_profiles` check replays the
recorded inputs, and a lane that silently disappeared would read as current.

A request fills five variables, each checked against a pattern by the
orchestrator and again by the client, and carries no free text:

| Variable | Accepted |
|---|---|
| `ADOPT_DIR` | `<ADOPT_ROOT>/<name>` where the name matches `[a-z0-9._-]+-adopt-[0-9]+` |
| `ADOPT_BASE_REF` | `origin/[A-Za-z0-9._/-]+` |
| `ADOPT_BLOCKER` | `conflict`, `behind` or `failing_check` |
| `ADOPT_FACTS_FILE` | a path under `<ADOPT_STATE_DIR>/runs/` whose segments hold only `A-Z a-z 0-9 . _ @ # + = : , -` and never start with a dot |
| `ADOPT_RESULT_FILE` | the same; neither file may be named `objects`, `work` or `bin`, which beside the result file are the run's own directories |

## What the client does

`src/mcp_handlers/support/adopt_lane_client.py`, run with `python -I`:

1. Validates the variables again, and then against the disk: `ADOPT_DIR`
   must still be that path once symlinks are resolved, be the top level of a
   *linked* git worktree on the branch `adopt/<pr>` (the number in its name)
   with a clean tree, and `ADOPT_BASE_REF` must be a fetched remote-tracking
   branch. A primary checkout or a clone is refused: its configuration, hooks
   and every branch would sit inside the directory the run may write. The
   facts file must exist; the result file's directory must exist. It records
   the branch head as `start_head`, the worktree's git directory and the
   repository's, and the bytes of the four files that say which repository
   and branch the worktree is (its `.git` file, and its git directory's
   `commondir`, `gitdir` and `HEAD`). It creates `refs/heads/adopt` and
   `logs/refs/heads/adopt` in the repository when a packed branch left them
   absent, because git must create the ref's lock file there and the run may
   not create directories in the repository.
2. Builds the prompt: the brief, then the validated worktree, branch, base
   ref, blocker and facts-file path. Nothing else. The facts file's CI log
   tails are untrusted text; the brief tells the model to read them as data.
3. Builds the child environment from an allowlist
   (`claude_cli_client.ENV_ALLOWLIST`), then removes anything named like a
   credential: the orchestrator's bearer, `GH_*`, `GITHUB_*` and GitHub App
   variables, provider API keys, `SSH_AUTH_SOCK`, and any name holding
   `TOKEN`, `SECRET`, `KEY` and the like. Git gets `GIT_CONFIG_GLOBAL=/dev/null`,
   `GIT_CONFIG_NOSYSTEM=1` and `GIT_TERMINAL_PROMPT=0` (no credential helper,
   alias or hook path from the operator's configuration, and no prompt), and
   commits as the name and address the operator's git configuration holds.
4. Puts a private shim directory first on `PATH`: `gh` and `unitares-github`
   exit 3 ("the broker publishes"); `git` refuses `push`, `send-pack` and
   `http-push`, refuses any call that defines an alias on the command line
   (`-c alias.x=`, `-calias.x=`, `--config-env`), refuses a configured alias
   (looked up with the same global options the call passed, so `-C` and
   `--git-dir` name the repository asked about), and hands every other
   subcommand to the real `git`, whose path is written into the shim and
   never read from the environment.
5. Gives the run an object store of its own. The repository's `objects`
   directory is not writable in the sandbox, so no run can delete or
   damage an object another worktree depends on. The client creates
   (or accepts, when the dispatcher already made it: an empty directory of
   this user's, never a link or one with anything in it)
   `objects` beside the result file (`<dirname(ADOPT_RESULT_FILE)>/objects`,
   that is `<state>/runs/<run>/objects`) and starts the model with
   `GIT_OBJECT_DIRECTORY` set to it and `GIT_ALTERNATE_OBJECT_DIRECTORIES`
   set to the repository's `objects`; for codex both are also in
   `shell_environment_policy.set`, so the commands the model runs see them.
   New commits, trees and blobs land only there, as loose objects and
   nothing else: every command also gets git configuration that turns off
   automatic gc, maintenance and repacking and the commit graph, reverse
   index and multi-pack index (`gc.auto=0`, `maintenance.auto=false`,
   `gc.autoDetach=false`, `core.commitGraph=false`,
   `gc.writeCommitGraph=false`, `fetch.writeCommitGraph=false`,
   `pack.writeReverseIndex=false`, `core.multiPackIndex=false`), through
   `GIT_CONFIG_COUNT` and its keys in the environment and in codex's
   `shell_environment_policy.set`; the git shim drops any other
   configuration from the environment and imposes exactly this set, and the
   client removes partial `tmp_*` files from the store when the model has
   exited. The directory outlives the
   client and is named in the result file as `objects_dir`: the broker reads
   the run's commits with the same two variables, then deletes it. Until it
   has, `refs/heads/adopt/<pr>` names a commit the repository alone cannot
   read.
6. Confines writes, and checks the confinement before the model starts.
     codex runs as `codex exec --ignore-user-config --ephemeral --json
     --color never -c <overrides> --model <model> -C <ADOPT_DIR>
     --output-last-message <file> -` with the prompt on standard input. The
     overrides select a fresh permission profile (reads only where granted
     by name, see *What a run can read*; writes only in the worktree, its
     own git directory, the run's own object store (item 5), three files for
     the one
     branch (`refs/heads/adopt/<pr>`, its `.lock` and its reflog, each by
     name, so another adoption's `adopt/<n>` cannot be moved or created), and
     a private scratch directory, with the
     four pointer files read-only again inside that set; no network for the
     commands it runs), `approval_policy="never"`,
     `project_doc_max_bytes=0`, an allow-list of variables for commands, and
     hooks, plugins, apps and browser off. The model is the one the operator's
     codex configuration names, else `gpt-6.1-sol`; its reasoning effort is
     carried over only when it is a plain lowercase word. The client refuses to
     start if administrator codex configuration exists or if `codex sandbox`
     under the same overrides can write outside the private directory.
     codex's permission syntax has no separate rule against renaming a
     writable directory itself; under the real `codex sandbox` (0.173.0)
     renaming the worktree, its git directory and the run's object store
     was denied all the same, and the pointer comparison after the run is
     what detects a swap. Inside that sandbox the login keychain is not
     usable either: `git credential-osxkeychain get` (by absolute path)
     fails, `security list-keychains` fails, and a keychain item that is
     found outside the sandbox is not found inside it (checked the same
     way). `XDG_RUNTIME_DIR` is neither inherited by the profile nor passed
     to the child.
7. Stops the CLI at its own deadline (1 700 s). From then on it runs no git
   command in the worktree: the run could write there, so a `.git` file or a
   configuration found there is no longer the dispatcher's, and a command
   such as `git status` would run whatever clean or process filter it named,
   outside the sandbox. It compares the four pointer files with the bytes
   recorded before the run, and reads the branch head from the repository
   recorded before the run, addressed by its git directory, with a query that
   reads a ref (not the commit, which is in the run's own object store)
   and starts no filter or hook. Before that
   read it kills what the CLI left running: the CLI's process group, then
   any process still in its session, any whose command line names the run's
   private directory, and any whose executable or working directory is
   inside the worktree or that directory. It never kills a process that
   existed before the CLI was launched (it lists the process ids first), so
   an editor or shell already open in the worktree is left alone, and it
   reads no process's environment. The sweep is best effort: a process that
   started a session of its own and left both directories is not found, and
   a process someone else starts in the worktree while a run is in flight
   does qualify.
8. Records the outcome, then removes its shim and private directories
   (read-only trees a build tool left there are opened up first, and a
   failure to remove them changes nothing), and writes `ADOPT_RESULT_FILE`
   atomically. What is left in the run directory is the facts file, the
   result file and the object store.

## The result file

```json
{"schema": "cirwel.pr_adopt_result.v1",
 "status": "fixed | no_change_needed | stopped | error | rate_limited",
 "reason": "one line, at most 300 characters",
 "attempts": 0,
 "model": "the model id run",
 "family": "openai",
 "start_head": "sha at launch",
 "end_head": "sha of adopt/<pr> at exit",
 "objects_dir": "<dirname(ADOPT_RESULT_FILE)>/objects, or empty when the run was refused before it was created"}
```

The client writes it, never the model, and the model cannot: the file is
outside what a run may write. `start_head` and `end_head` come from
`git rev-parse`. `status` comes from the `ADOPT_RESULT:` line the brief asks
the model to print last, with these corrections:

- no such line in the final message: `error`;
- any of the four pointer files differs from before the run (which includes
  the worktree leaving its branch): `error`, reason `repository pointers
  changed`, whatever the model reported;
- `fixed`, but the branch head did not move: `error`;
- the branch `adopt/<pr>` is gone or names no commit at exit: `error`,
  reason `adopt branch missing`, whatever the model reported;
- the client's deadline: `error`;
- the CLI failed within 30 seconds with a usage-limit or quota message:
  `rate_limited`;
- a refused request, a failed confinement check or an exception in the
  client: `error`, with the reason.

Whether the run left uncommitted changes is not checked: that needs
`git status` in the worktree, which is exactly what must not run there
afterwards, and only commits can be pushed.

It is written on every exit path the client survives, SIGTERM and SIGINT
included, and on each of them `end_head` is read again after the CLI has been
stopped, so a run that committed and was then interrupted records where the
branch is, not where it started. Two
cases leave no file, and the broker reads a missing file as `error`: a
request whose `ADOPT_RESULT_FILE` itself fails validation (there is nowhere
checked to write), and a stop through the orchestrator
(`DELETE /v1/executions/:id` or its own `max_runtime_ms`), which is a SIGKILL
of the whole tree.

Exit statuses: 0 when the model reported a result, 1 for `error`, 2 for a
refused request, 75 for `rate_limited`, 124 at the deadline, 127 for a
missing CLI.

## What a run can read

The permission profile starts from nothing readable (`":root" = "deny"`)
plus codex's own minimal runtime set (`":minimal"`), and grants reads by
name. `HOME` must be set and be this user's home directory as the account
database has it, or the run is refused: the set below and the denials under
it are built from it. `CODEX_HOME`, when set, must be absolute; the child is
given that value, or `.codex` under the checked home directory.

The run's shims (`bin`) and private scratch (`work`, with `TMPDIR` inside
it) are created beside the result file, in `<state>/runs/<run>/`, never
under a temporary directory, and removed at exit.

| Readable | Why |
|---|---|
| `/usr`, `/bin`, `/sbin`, `/System` (and `/lib`, `/lib64` where they exist) | the system's programs and libraries; nothing starts without them |
| `/Library` | installed frameworks and developer tools: the python.org interpreter and its site-packages, the command line tools |
| `/opt/homebrew` | git, the Erlang and Elixir toolchain, node |
| `/etc`, `/private/etc` | resolver, certificates, time zone (`ssh/`, `sudoers`, `sudoers.d/`, `master.passwd` and `shadow` are denied) |
| `/dev` | devices (`/dev/null`, `/dev/urandom`) |
| the directory the codex binary is invoked from, and its real one | codex's sandbox helper re-executes the binary |
| each `PATH` directory outside the home directory | so the commands `PATH` names can be found |
| the installation of `python3`, `python`, `node`, `npm`, `mix`, `elixir`, `erl`, `make` as `PATH` resolves each, and of codex, the real `git` and the interpreter the git shim runs under (the directory the program was found in, its real directory and, when that is a `bin`, the tree above it) | the interpreter and toolchain the repository's tests run under, wherever they were installed; this is the only way a path under the home directory (a version manager's tree) becomes readable |
| the repository's git directory | the base branch's objects and refs, read-only apart from the three branch files |
| `ADOPT_FACTS_FILE` and the brief | the run's inputs |
| the run's shim directory | the `git`, `gh` and runner shims; read-only |
| what the run may write (the worktree, its git directory, the run's object store, its private scratch directory) | |

Never granted: the home directory or a parent of it. Nothing is left out
quietly to keep it so. A program reached through a link under the home
directory, or one whose installation is the home directory or holds it, is
a refusal; a program really installed under the home directory (a version
manager's tree) is granted by exactly that tree. `PATH` directories under
the home directory that hold none of these programs are not granted. So the
rest of the home directory is unreadable: other repositories and worktrees,
`~/.local/state` (the orchestrator's node cookie is under it) apart from the
facts file and the run's object store, `~/.config`, `~/.codex`, `~/.claude`,
`~/.ssh`, `~/.aws`, `~/.gnupg`, `~/Library`, shell startup files and
everything else not named. No package cache (`~/.hex`, `~/.mix`, `~/.cache`,
a user site-packages directory) is granted: on the machine this was checked
on, `python3 -m pytest` on the repository's tests and `mix --version` ran
without one. A test that needs one fails, and the brief has the model say
so.

Under that sits a second layer of explicit denials, which outrank every
grant, so a mistake in the read set cannot expose them: `~/.ssh`, `~/.gnupg`,
`~/.netrc`, `~/.git-credentials`, `~/.config`, `~/.aws`, `~/.codex`,
`~/.claude`, `~/.docker`, `~/.kube`, `~/.local/state/unitares`,
`~/.local/share/keyrings`, `~/Library/Keychains`,
`~/Library/Application Support`, `~/Library/Cookies` (each as written, under
the home directory's real path, and where it resolves through symlinks), the
system credential files named above, and the shared temporary directories
(`/tmp`, `/var/tmp`). There are no exceptions to these. Before anything is
created, the client resolves what the run needs (the worktree and its git
directory, the repository, the facts file, the brief, the run directory,
and afterwards every path it is about to grant) and every denied entry, and
refuses the run when one is under the other by either spelling: `needed
path under a denied directory: <which> is under <entry>`. A state directory
under `~/.local/state/unitares`, `~/.config` or `/tmp` is refused that way.
`~/.local/state` is not denied whole, because the dispatcher's state
directory (`~/.local/state/cirwel/pr-adopt` as deployed) is under it; the
rest of it is unreadable by not being granted.

Every environment the client does not recognise ends the same way: exit 2
and an `error` result with a one-line reason, before the model is started.

The `codex sandbox` probe that precedes every run uses the same overrides
and the child's own scrubbed environment.

## What the caller must do

The client has no pull request metadata, by design: no body, no comments, no
author data reaches it or the model. Three things are therefore the
dispatcher's, and this lane relies on them:

- **An adoption route already met.** The lane and its brief assert no
  authority of their own. The dispatcher starts a run only for a pull
  request that has already met an adoption route in the house rules: the
  queue's rule for an `approved-to-merge` pull request stuck for at least
  twelve hours with no activity, applied without a per-request instruction
  under the operator's standing grant of 2026-12-04. It says so by writing
  the facts file with `"schema": "cirwel.pr_adopt_facts.v1"`; the brief
  tells the model to stop when the facts file does not carry it.
- **Author family on sensitive paths.** A pull request that touches a path in
  `scripts/dev/review_policy.json` `second_family_paths` must keep all its
  committers in one model family, and a merge of the base is a commit. The
  dispatcher must not launch a lane whose family (`adopt.codex` is
  `openai`) is not already an author family on such a pull
  request, and the broker refuses the push in that case as well. Nothing in
  this repository checks it.
- **One exact commit.** The broker validates and pushes the commit
  `end_head` names, not the branch, reading it from `objects_dir` with the
  repository's `objects` as an alternate, and deletes `objects_dir` when it
  is done with the run. A branch that moves after the result is
  written (a process the sweep above did not find) is then not published
  unvalidated.

## What this does not bound

- The shims are guardrails, not a boundary: a command can call the real
  `git` by its path. What stops a push is that the child holds no credential
  and that its commands have no network.
- codex ignores project instruction files but still sees the repository's
  skills. The pull request's content is
  therefore able to steer its adopter; the broker's rules, not the brief, are
  what bound the outcome.
- The read set still includes everything installed under the system roots
  and Homebrew, and the whole of the repository's git directory (every
  branch's objects, not only this pull request's).
- codex's commands have no network, so a test that needs a database or
  another local service fails under `adopt.codex`; the brief tells the model
  to say so and stop.

## Why there is no agy lane

An agy profile was built and then removed before this lane was first
used. agy keeps its subscription login in the macOS login keychain, so a run
needs that keychain, and its commands need network access to reach the
model. The operator's GitHub credential can live in the same keychain. A run
steered by a pull request's content could therefore read that credential and
publish outside the broker, and no sandbox profile separates "agy's own
token" from "everything else in the keychain". codex has neither need: its
commands run with no network and cannot use the keychain.

Adding an agy lane needs a credential store that holds only agy's own token
(a dedicated keychain or account that carries nothing else), so that what
the run can reach is worth nothing beyond the run. Until then the generator
writes no agy profile and the client refuses `ADOPT_BACKEND=agy`.

## Operating it

The profiles file is written by `scripts/ops/orchestrator-profiles.py`, which
the orchestrator's `elixir/agent_orchestrator/scripts/start.sh` runs before
boot when `AGENT_ORCHESTRATOR_PROFILES_GENERATE=1`. To add the adoption
lanes, set these beside the existing profile settings and restart the
orchestrator the usual way:

```sh
AGENT_ORCHESTRATOR_PROFILES_FILE=...            # already required for any profile
AGENT_ORCHESTRATOR_PROFILES_GENERATE=1
AGENT_ORCHESTRATOR_PROFILES_ADOPT_ROOT=/path/to/worktrees
AGENT_ORCHESTRATOR_PROFILES_ADOPT_STATE_DIR=/path/to/state/pr-adopt
```

The same thing by hand, from the deployment tree (never a worktree agents
edit), keeping every option the file was last generated with:

```sh
python3 -I scripts/ops/orchestrator-profiles.py --out "$AGENT_ORCHESTRATOR_PROFILES_FILE" \
  ...existing options... \
  --adopt-root /path/to/worktrees --adopt-state-dir /path/to/state/pr-adopt
```

Each write records its inputs beside the file (`<file>.inputs.json`), the
orchestrator re-reads the file when its digest changes, and
`python3 -I scripts/ops/orchestrator-profiles.py --replay <file>.inputs.json
--check` reports whether the file is current (the doctor's
`orchestrator_profiles` check). The orchestrator regenerates the file every
minute from the recorded inputs and refuses profile spawns while it is stale.

A run is started by the dispatcher, with an idempotency key naming the pull
request and its head:

```sh
curl -s -X POST http://127.0.0.1:8789/v1/agents \
  -H "Authorization: Bearer $AGENT_ORCHESTRATOR_BEARER_TOKEN" \
  -H "Content-Type: application/json" \
  -H "Idempotency-Key: adopt:<owner>/<repo>#<pr>@<head sha>" \
  -d '{"profile": "adopt.codex",
       "vars": {"ADOPT_DIR": "/path/to/worktrees/<repo>-adopt-<pr>",
                "ADOPT_BASE_REF": "origin/<base>",
                "ADOPT_BLOCKER": "behind",
                "ADOPT_FACTS_FILE": "/path/to/state/pr-adopt/runs/<run>/facts.json",
                "ADOPT_RESULT_FILE": "/path/to/state/pr-adopt/runs/<run>/result.json"},
       "max_runtime_ms": 1800000}'
```

The orchestrator's bearer is held by the dispatcher and never reaches the
child. `POST /v1/executions/:id/await` clamps its timeout to 120 s and a
finished result is retained for five minutes, so a run is followed by
`GET /v1/executions` (live ids) and the result file, not by awaiting.
