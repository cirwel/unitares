# deploy-lib.sh — shared building blocks for the per-service deploy scripts.
#
# SOURCED, never executed. Each deploy-*.sh keeps its own linear story (compile
# step, verify probe, rollback policy — the genuinely service-specific parts)
# and sources this file for the blocks that used to be pasted five times and
# had already drifted between copies:
#
#   deploy_lib_acquire_lock        serialize deploys of the shared worktree
#   deploy_lib_require_plist_target  refuse when the LaunchAgent still loads
#                                    from the dev checkout (false-success guard)
#   deploy_lib_ff_worktree         fetch + create-if-missing + ff-only merge
#   deploy_lib_nudge_lease_plane   #1277 fix 1: restart the plane when the
#                                  shared worktree moves under it
#   deploy_lib_poll                bounded retry loop for verify probes
#   deploy_lib_restart_service     bootstrap a known-unloaded service;
#                                  kickstart when a loaded service's plist is
#                                  unchanged since the last deploy-driven
#                                  restart; full RELOAD (bootout + bootstrap)
#                                  when it changed —
#                                  kickstart reuses the cached service
#                                  definition, so plist env edits silently
#                                  never load (bit live 2026-08-27)
#   deploy_lib_apply_env_overlay   write a deployment env overlay into the live
#                                  plist so the restart above reloads it
#
# CONTRACT (enforced by scripts/dev/check-deploy-lib.sh):
#   - The lock-key derivation below must stay byte-identical to the historical
#     per-script copies. During any window where an old-copy script and a
#     lib-based script coexist on an operator machine (partial pull, deploy
#     worktree mid-ff), mutual exclusion only holds if both derive the SAME
#     lock path from the same DEPLOY value.
#   - macOS stock bash is 3.2: no associative arrays, no ${var,,}, and empty
#     arrays trip `set -u` without the ${arr[@]+"${arr[@]}"} guard.
#   - Every function is safe under the callers' `set -euo pipefail`.
#
# Globals published (read-only for callers):
#   DEPLOY_LIB_LOCK_DIR   lock path held by this process
#   DEPLOY_LIB_PREV       worktree HEAD before the ff (rollback target)
#   DEPLOY_LIB_FRESH      1 if ff_worktree had to CREATE the worktree
#                         (gitignored deps/_build are gone — see #1277)

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  echo "deploy-lib.sh is a library — source it from a deploy script, do not run it" >&2
  exit 2
fi

# ── Serialize deploys (shared worktree) ──────────────────────────────────────
# All per-service scripts fast-forward the SAME deploy worktree, and rollback
# paths run `git reset --hard $PREV` — two deploys at once race the git index,
# and a rollback can revert a parallel deploy to a stale commit (silent
# regression + a false "OK"). macOS has no flock(1), so guard with an atomic
# mkdir lock keyed to the worktree path (shared key ON PURPOSE across every
# service that shares the worktree), reclaiming it only if the holder process
# is dead. Override via UNITARES_DEPLOY_LOCK.
#
# usage: deploy_lib_acquire_lock TAG DEPLOY_PATH
# Installs an EXIT trap to release the lock; callers must not overwrite the
# EXIT trap afterwards (append to deploy_lib_release_lock instead if needed).
deploy_lib_acquire_lock() {
  local tag="$1" deploy="$2" holder
  DEPLOY_LIB_LOCK_DIR="${UNITARES_DEPLOY_LOCK:-${TMPDIR:-/tmp}/unitares-deploy$(printf '%s' "$deploy" | tr -c 'A-Za-z0-9' '_').lock}"
  if ! mkdir "$DEPLOY_LIB_LOCK_DIR" 2>/dev/null; then
    holder="$(cat "$DEPLOY_LIB_LOCK_DIR/pid" 2>/dev/null || echo '?')"
    if [[ "$holder" != '?' ]] && ! kill -0 "$holder" 2>/dev/null; then
      echo "[$tag] reclaiming stale deploy lock (holder PID $holder is dead): $DEPLOY_LIB_LOCK_DIR" >&2
      rm -rf "$DEPLOY_LIB_LOCK_DIR"
      mkdir "$DEPLOY_LIB_LOCK_DIR" 2>/dev/null || { echo "[$tag] lost a lock race — another deploy just started; refusing" >&2; exit 1; }
    else
      echo "[$tag] another deploy is in progress (lock: $DEPLOY_LIB_LOCK_DIR, holder PID $holder) — refusing to run concurrently" >&2
      exit 1
    fi
  fi
  printf '%s' "$$" > "$DEPLOY_LIB_LOCK_DIR/pid"
  trap deploy_lib_release_lock EXIT
}

deploy_lib_release_lock() {
  [[ -n "${DEPLOY_LIB_LOCK_DIR:-}" ]] && rm -rf "$DEPLOY_LIB_LOCK_DIR"
}

# ── Pre-flight: the LaunchAgent must load from the deploy worktree ───────────
# `launchctl kickstart` restarts the process but does NOT re-read the plist, so
# if the plist still points at the dev checkout, a kickstart restarts the OLD
# code and the health probe passes against it — the false-success failure mode
# this preflight exists to prevent. Changing WHERE a service runs from is a
# one-time operator-interactive RELOAD (unload + load from a login shell).
#
# usage: deploy_lib_require_plist_target TAG PLIST NEEDLE [opts]
#   --require-exists   a missing plist is a hard error (default: missing passes,
#                      for services whose install is optional on a machine)
#   --allow-env VAR    escape hatch: VAR=1 downgrades the refusal to a warning
#                      (default: no escape hatch — hard refuse on mismatch)
#   --recipe TEXT      extra stderr guidance printed on refusal (the service's
#                      one-time migration recipe)
#   --recipe-handles-reload
#                      the recipe is a self-contained migration command; do not
#                      append the generic unload/load command after it
deploy_lib_require_plist_target() {
  local tag="$1" plist="$2" needle="$3"; shift 3
  local require_exists=0 allow_env="" recipe="" recipe_handles_reload=0
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --require-exists) require_exists=1; shift ;;
      --allow-env) allow_env="$2"; shift 2 ;;
      --recipe) recipe="$2"; shift 2 ;;
      --recipe-handles-reload) recipe_handles_reload=1; shift ;;
      *) echo "[$tag] deploy_lib_require_plist_target: unknown option $1" >&2; exit 2 ;;
    esac
  done

  if [[ ! -f "$plist" ]]; then
    if [[ "$require_exists" == 1 ]]; then
      echo "[$tag] $plist not installed — install the LaunchAgent first (see CLAUDE.md setup)" >&2
      exit 1
    fi
    return 0
  fi

  grep -q "$needle" "$plist" && return 0

  echo "[$tag] REFUSING: the LaunchAgent plist does not point at the deploy worktree ($needle)." >&2
  echo "[$tag] kickstart would restart the OLD code and this script would lie about success." >&2
  echo "[$tag] One-time migration (interactive login shell — a RELOAD, kickstart won't re-read the plist):" >&2
  if [[ -n "$recipe" ]]; then
    printf '%s\n' "$recipe" >&2
  fi
  if [[ "$recipe_handles_reload" != 1 ]]; then
    echo "[$tag]   launchctl unload \"$plist\" && launchctl load \"$plist\"" >&2
  fi
  if [[ -n "$allow_env" ]]; then
    if [[ "${!allow_env:-0}" == "1" ]]; then
      echo "[$tag] WARNING: $allow_env=1 set — restarting the dev checkout anyway (this deploy will NOT take effect on the deploy worktree)." >&2
      return 0
    fi
    echo "[$tag] Refusing (set $allow_env=1 to restart the dev checkout anyway)." >&2
    exit 2
  fi
  exit 1
}

# A caller that reviewed migrations can bind this deployment to that exact
# commit. Scope the pin by git-common-dir: all UNITARES worktrees share it,
# while the same sweep's bridge/plugin/host-adapter repositories do not.
# The pair is optional for direct deploy callers, but a partial or unreadable
# pair fails closed. Never infer that an unreadable repo is an unrelated repo.
deploy_lib_expected_revision_for() {
  local tag="$1" repo="$2" expected="${UNITARES_DEPLOY_EXPECTED_REVISION:-}"
  local pinned_repo="${UNITARES_DEPLOY_EXPECTED_REPO:-}" common pinned_common common_path pinned_path
  [[ -z "$expected" && -z "$pinned_repo" ]] && return 0
  if [[ -z "$pinned_repo" || ! "$expected" =~ ^[0-9a-f]{40}$ && ! "$expected" =~ ^[0-9a-f]{64}$ ]]; then
    echo "[$tag] REFUSING: expected revision requires a full commit SHA and UNITARES_DEPLOY_EXPECTED_REPO." >&2
    return 1
  fi
  # Check each Git lookup separately: a failed substitution inside cd can
  # become cd "", which succeeds on Bash and would misclassify invalid scope.
  common_path="$(git -C "$repo" rev-parse --git-common-dir)" || return 1
  pinned_path="$(git -C "$pinned_repo" rev-parse --git-common-dir)" || return 1
  common="$(cd "$repo" && cd "$common_path" && pwd -P)" || return 1
  pinned_common="$(cd "$pinned_repo" && cd "$pinned_path" && pwd -P)" || return 1
  [[ "$common" != "$pinned_common" ]] || printf '%s\n' "$expected"
}

deploy_lib_verify_expected_revision() {
  local tag="$1" repo="$2" ref="${3:-HEAD}" expected actual
  expected="$(deploy_lib_expected_revision_for "$tag" "$repo")" || return 1
  [[ -z "$expected" ]] && return 0
  actual="$(git -C "$repo" rev-parse --verify "$ref^{commit}")" || return 1
  if [[ "$actual" != "$expected" ]]; then
    echo "[$tag] REFUSING: revision changed since migration review (expected $expected, found $actual). Re-run the update to inspect the new target." >&2
    return 1
  fi
  if [[ "$ref" == HEAD ]]; then
    deploy_lib_verify_migration_sources "$tag" "$repo" || return 1
  fi
}

# Includes such as migration 002's knowledge_schema.sql live beside the
# numbered files. Check that whole SQL tree, both before advancing an existing
# checkout and again when verifying HEAD immediately before migration apply.
deploy_lib_verify_migration_sources() {
  local tag="$1" repo="$2" expected dirty ignored
  expected="$(deploy_lib_expected_revision_for "$tag" "$repo")" || return 1
  [[ -z "$expected" ]] && return 0
  dirty="$(git -C "$repo" status --porcelain --untracked-files=all -- db/postgres scripts/dev)" || return 1
  # Ignoring a SQL/Python source file does not stop the planner/importer from
  # executing it. Do not mistake an ignored extra migration for reviewed code.
  ignored="$(git -C "$repo" ls-files --others --ignored --exclude-standard -- ':(glob)db/postgres/**/*.sql' ':(glob)scripts/dev/**/*.py')" || return 1
  if [[ -n "$dirty$ignored" ]]; then
    echo "[$tag] REFUSING: migration sources/planner have local changes outside the inspected commit." >&2
    return 1
  fi
}

# Run a git mutation against a deployment worktree, unlocking tracked files via
# deploy-tree-lock when installed so OS-level read-only hardening works below
# IDE hooks. Falls back transparently when deploy-tree-lock is absent (CI,
# fresh hosts) or explicitly disabled (UNITARES_DEPLOY_TREE_LOCK=none|0).
# A configured non-executable override fails closed instead of silently
# bypassing the lock wrapper.
# Capture the operator's HOME at library source time so callers like
# deploy-lease-plane.sh that temporarily override HOME still resolve the
# operator's deploy-tree-lock binary on refusal/restore paths.
_DEPLOY_LIB_OPERATOR_HOME="${HOME:-}"
_DEPLOY_LIB_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" 2>/dev/null && pwd -P || true)"

_deploy_lib_with_tree_lock() {
  local deploy="$1" lock_bin="" bundled="" _lrc=0
  shift
  if [[ -n "${UNITARES_DEPLOY_TREE_LOCK:-}" ]]; then
    if [[ "$UNITARES_DEPLOY_TREE_LOCK" == "none" || "$UNITARES_DEPLOY_TREE_LOCK" == "0" ]]; then
      "$@"
      return $?
    fi
    if [[ "$UNITARES_DEPLOY_TREE_LOCK" == "auto" ]]; then
      bundled="${_DEPLOY_LIB_DIR}/deploy-tree-lock"
      if [[ ! -x "$bundled" ]]; then
        echo "[deploy-lib] REFUSING: UNITARES_DEPLOY_TREE_LOCK=auto but bundled $bundled is not executable" >&2
        return 126
      fi
      "$bundled" run "$deploy" -- "$@"
      return $?
    fi
    if [[ ! -x "$UNITARES_DEPLOY_TREE_LOCK" ]]; then
      echo "[deploy-lib] REFUSING: UNITARES_DEPLOY_TREE_LOCK=$UNITARES_DEPLOY_TREE_LOCK is not executable" >&2
      return 126
    fi
    "$UNITARES_DEPLOY_TREE_LOCK" run "$deploy" -- "$@"
    return $?
  fi
  for lock_bin in \
    "${_DEPLOY_LIB_OPERATOR_HOME}/scripts/bin/deploy-tree-lock" \
    "${_DEPLOY_LIB_OPERATOR_HOME}/.local/bin/deploy-tree-lock" \
    "$HOME/scripts/bin/deploy-tree-lock" \
    "$HOME/.local/bin/deploy-tree-lock"
  do
    if [[ -n "$lock_bin" && -x "$lock_bin" ]]; then
      "$lock_bin" run "$deploy" -- "$@"
      return $?
    fi
  done
  # Self-contained public fallback: if the operator locked `$deploy` using the
  # bundled scripts/ops/deploy-tree-lock without installing a user-bin symlink,
  # preserve that lock transparently without unexpectedly locking unlocked trees.
  bundled="${_DEPLOY_LIB_DIR}/deploy-tree-lock"
  if [[ -n "$_DEPLOY_LIB_DIR" && -x "$bundled" && -e "$deploy/.git" ]]; then
    "$bundled" status --any-locked "$deploy" >/dev/null 2>&1 || _lrc=$?
    if [[ "$_lrc" -eq 0 ]]; then
      "$bundled" run "$deploy" -- "$@"
      return $?
    elif [[ "$_lrc" -ne 3 ]]; then
      echo "[deploy-lib] REFUSING: could not verify lock state of $deploy via $bundled (rc=$_lrc)" >&2
      return 126
    fi
  fi
  "$@"
}

# Run a recovery git reset inside the deploy-tree lock wrapper while cleanly
# separating "reset succeeded, relock failed (rc=75)" from "reset or wrapper
# failed". A sentinel file proves reset completion when TMPDIR is writable; a
# sentinel write failure never fails an rc=0 reset, while a combined mktemp +
# relock failure fails closed because reset completion cannot be confirmed.
_deploy_lib_run_recovery_reset() {
  local tag="$1" deploy="$2" ref="$3" mode="$4" sentinel="" rc=0
  sentinel="$(mktemp "${TMPDIR:-/tmp}/deploy-reset-ok.XXXXXX" 2>/dev/null || true)"
  [[ -n "$sentinel" ]] && rm -f "$sentinel"
  if [[ "$mode" == "keep" ]]; then
    # Unlocking updates tracked-file ctimes; `git reset --keep` does not refresh
    # the index first and would abort with "not uptodate" across a second boundary
    # under core.trustctime=true unless refreshed inside the same unlocked window.
    _deploy_lib_with_tree_lock "$deploy" \
      sh -c 'git -C "$1" update-index -q --refresh >/dev/null 2>&1 || true; git -C "$1" reset --keep "$2" || exit $?; [ -n "$3" ] && { : > "$3" 2>/dev/null || true; }; exit 0' _ "$deploy" "$ref" "$sentinel" || rc=$?
  else
    _deploy_lib_with_tree_lock "$deploy" \
      sh -c 'git -C "$1" reset --hard "$2" || exit $?; [ -n "$3" ] && { : > "$3" 2>/dev/null || true; }; exit 0' _ "$deploy" "$ref" "$sentinel" || rc=$?
  fi
  if [[ "$rc" -eq 0 ]]; then
    [[ -n "$sentinel" ]] && rm -f "$sentinel"
    return 0
  fi
  if [[ -n "$sentinel" && -f "$sentinel" ]]; then
    rm -f "$sentinel"
    echo "[$tag] WARNING: rollback reset reached ${ref:0:8} but relock failed (rc=$rc) — continuing recovery." >&2
    return 0
  fi
  [[ -n "$sentinel" ]] && rm -f "$sentinel"
  return "$rc"
}

# Recovery for a revision refusal must preserve local edits. --keep aborts
# rather than overwriting a conflicting edit or untracked file. Never restart
# after a refusal, including when safe automatic recovery is impossible.
deploy_lib_restore_reviewed_worktree() {
  local tag="$1" repo="$2" previous="$3" rc=0
  echo "[$tag] restoring pre-deploy revision ${previous:0:8}, preserving local edits" >&2
  _deploy_lib_run_recovery_reset "$tag" "$repo" "$previous" keep || rc=$?
  if [[ "$rc" -ne 0 ]]; then
    echo "[$tag] RECOVERY REQUIRED: automatic rollback failed (lock wrapper error or conflicting local changes); reconcile $repo before restarting any service." >&2
    return 1
  fi
}

# Hard rollback helper for deploy scripts that rebuild and restart PREV after a
# failed compile/restart.
deploy_lib_reset_worktree_hard() {
  local tag="$1" deploy="$2" ref="$3" rc=0
  _deploy_lib_run_recovery_reset "$tag" "$deploy" "$ref" hard || rc=$?
  if [[ "$rc" -ne 0 ]]; then
    echo "[$tag] RECOVERY REQUIRED: rollback reset to ${ref:0:8} failed or could not be confirmed (rc=$rc) — reconcile $deploy before restarting." >&2
    return "$rc"
  fi
}

# ── Fetch + worktree-create-if-missing + ff-only ─────────────────────────────
# Never a destructive reset: ff-only refuses if it would lose work. Publishes
# DEPLOY_LIB_PREV (the rollback target) and DEPLOY_LIB_FRESH (worktree was just
# created, so gitignored deps/ + _build/ are GONE while a running BEAM keeps
# serving in-RAM modules — the 06-27 ~5.4h fail-open, #1277).
#
# usage: deploy_lib_ff_worktree TAG REPO DEPLOY_PATH
# Does $repo already have a worktree at $deploy?
#
# `git worktree list --porcelain` prints RESOLVED paths, so a literal string
# compare against the caller's argument reports "missing" whenever any parent is
# a symlink — on macOS /tmp -> /private/tmp does exactly this. The old
# `grep -qx "worktree $deploy"` then fell through to `git worktree add` on a
# directory that already existed, and the deploy died on
# `fatal: '<path>' already exists` instead of fast-forwarding. Production dodged
# it only because $HOME/projects has no symlink in it; the lib's own test suite
# runs in /tmp and has been red on this.
#
# Both sides are resolved with `pwd -P` before comparing, so symlinked and
# case-folded paths (Projects vs projects on APFS) match the same worktree.
_deploy_lib_worktree_exists() {
  local repo="$1" deploy="$2" want w found=1
  want="$(cd "$deploy" 2>/dev/null && pwd -P)" || want="$deploy"
  [ -n "$want" ] || want="$deploy"
  # Process substitution keeps the loop in THIS shell, so `found` survives it
  # (a `... | while` pipeline would assign in a subshell and always report 1).
  while IFS= read -r w; do
    w="${w#worktree }"
    [ "$(cd "$w" 2>/dev/null && pwd -P || printf '%s' "$w")" = "$want" ] && { found=0; break; }
  done < <(git -C "$repo" worktree list --porcelain 2>/dev/null | grep '^worktree ')
  return "$found"
}

# usage: deploy_lib_ff_worktree TAG REPO DEPLOY [--detach] [--branch NAME]
#
# --detach creates the worktree on a DETACHED origin/<trunk> instead of the
# `<trunk>` branch. Required for any second dedicated worktree: git allows one
# checkout of a branch across a repo, and `master` is already held by
# unitares-deploy, so a branch-mode `worktree add` fails with "already used by
# worktree at ...". The orchestrator's tree is detached for exactly this reason.
# Fast-forwarding works identically either way (`merge --ff-only` advances a
# detached HEAD), so this only affects the create-if-missing path.
#
# --branch NAME names the trunk when it is not `master` (the default, which is
# every unitares-repo caller). The fleet is not single-repo: the discord-bridge
# lives in cirwel/unitares-discord-bridge, whose trunk is `main`. Before this
# flag the ref was hardcoded three ways in this function, so a `main` repo could
# not use the lib at all and its deploy script would have had to re-inline the
# whole ff block — the exact drift this library exists to prevent. Nothing else
# about the flow changes; this only chooses which ref is fetched, checked out on
# create, and fast-forwarded to.
deploy_lib_ff_worktree() {
  local tag="$1" repo="$2" deploy="$3" detach=0 branch="master" target
  shift 3
  while [ $# -gt 0 ]; do
    case "$1" in
      --detach) detach=1 ;;
      --branch)
        shift
        branch="${1:-}"
        [ -n "$branch" ] || { echo "[$tag] deploy_lib_ff_worktree: --branch needs a value" >&2; return 2; }
        ;;
      *) echo "[$tag] deploy_lib_ff_worktree: unknown arg $1" >&2; return 2 ;;
    esac
    shift
  done
  echo "[$tag] fetching origin/$branch"
  git -C "$repo" fetch origin "$branch" --quiet || return 1
  target="$(git -C "$repo" rev-parse --verify "origin/$branch^{commit}")" || return 1
  deploy_lib_verify_expected_revision "$tag" "$repo" "$target" || return 1

  DEPLOY_LIB_FRESH=0
  if _deploy_lib_worktree_exists "$repo" "$deploy"; then
    # Refuse before the merge, so rejected local SQL/planner edits cannot leave
    # on-disk service code ahead of the still-unmigrated database.
    deploy_lib_verify_migration_sources "$tag" "$deploy" || return 1
  else
    if [ "$detach" = 1 ]; then
      echo "[$tag] creating dedicated deploy worktree at $deploy (detached at origin/$branch)"
      git -C "$repo" worktree add --detach "$deploy" "$target" || return 1
    else
      echo "[$tag] creating dedicated deploy worktree at $deploy (on $branch)"
      git -C "$repo" worktree add "$deploy" "$branch" || return 1
    fi
    DEPLOY_LIB_FRESH=1
  fi

  DEPLOY_LIB_PREV="$(git -C "$deploy" rev-parse HEAD)" || return 1
  echo "[$tag] fast-forwarding $deploy to origin/$branch (ff-only; was ${DEPLOY_LIB_PREV:0:8})"
  # Merge the resolved object, not a remote-tracking ref another fetch can move
  # after verification. All callers hold the deployment checkout's lock.
  if ! _deploy_lib_with_tree_lock "$deploy" git -C "$deploy" merge --ff-only "$target"; then
    # If the merge advanced HEAD before a post-merge relock failed, restore PREV
    # so on-disk code is not left ahead of the running process.
    if [[ "$(git -C "$deploy" rev-parse HEAD 2>/dev/null || true)" != "$DEPLOY_LIB_PREV" ]]; then
      deploy_lib_restore_reviewed_worktree "$tag" "$deploy" "$DEPLOY_LIB_PREV" || :
    fi
    return 1
  fi
  if ! deploy_lib_verify_expected_revision "$tag" "$deploy" HEAD; then
    deploy_lib_restore_reviewed_worktree "$tag" "$deploy" "$DEPLOY_LIB_PREV" || :
    return 1
  fi
}

# ── #1277 fix 1: restart the lease plane at disturbance time ─────────────────
# The ff above may have moved the SHARED worktree under the running BEAM
# (RAM-vs-disk drift). Nudge the plane now, not at first failure. Best-effort
# (`|| true` semantics): a failed nudge is a loud warning, never a deploy
# abort — the acquire-healthcheck auto-restart (#1284) remains the backstop.
# Must be called after deploy_lib_ff_worktree (uses its published globals).
#
# usage: deploy_lib_nudge_lease_plane TAG SCRIPT_NAME DEPLOY_PATH
deploy_lib_nudge_lease_plane() {
  local tag="$1" script_name="$2" deploy="$3" ops_dir
  ops_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
  if [[ "${DEPLOY_LIB_FRESH:-0}" == 1 ]]; then
    UNITARES_MCP_DEPLOY="$deploy" "$ops_dir/nudge-lease-plane.sh" --reason "$script_name: deploy worktree re-created (deps/_build gone)" || true
  else
    UNITARES_MCP_DEPLOY="$deploy" "$ops_dir/nudge-lease-plane.sh" --reason "$script_name: shared-worktree ff" \
      --if-changed "$DEPLOY_LIB_PREV" "$(git -C "$deploy" rev-parse HEAD)" || true
  fi
}

# ── Restart with plist-drift detection ───────────────────────────────────────
# `launchctl kickstart -k` restarts the PROCESS but reuses the CACHED service
# definition — a plist edit (EnvironmentVariables above all) silently never
# loads. That bit live on 2026-08-27: a governance env flag was added to the
# plist, the deploy tooling kickstarted, and the flag did not exist in the
# running service. Only a RELOAD (bootout + bootstrap) re-reads the plist.
#
# Detection is a content-hash sidecar, not launchctl-output parsing: after
# every successful deploy-driven restart the plist's sha256 is recorded; a
# mismatch (or no sidecar yet) means the file changed since the service
# definition was last known-loaded, so the restart must be a reload. This is
# uniform for added, changed, AND removed keys, and immune to the launchd-
# injected entries (`OSLogRateLimit` etc.) that make print-output diffing
# false-positive. Known residual: an operator who edits the plist and reloads
# BY HAND leaves the sidecar stale, so the next deploy does one unnecessary
# reload and self-heals — the safe direction.
#
# A MISSING sidecar is not evidence the plist changed — it is evidence there
# is no baseline (fresh machine, first run after rollout, state dir cleaned).
# That case ADOPTS the current hash and kickstarts: absence of state is the
# safe case, never a trigger for the heavy restart. The one-time cost is that
# drift which predates the very first baseline is not caught; any edit after
# it is.
#
# Failure policy — REFUSE, never false-success (the same doctrine as
# deploy_lib_require_plist_target and deploy-mcp.sh's migration gate):
#   - after bootout, WAIT for the label to actually leave the domain
#     (launchd tears down asynchronously; `print` still reports the job,
#     state = SIGTERMed, for seconds — an immediate bootstrap races that
#     teardown and can leave the job unloaded entirely; observed and fixed
#     once already in migrate-openai-gov-proxy.sh). Budget 30s, past the
#     default 20s SIGTERM→SIGKILL grace;
#   - still loaded after the wait (bootout refused / teardown wedged): the
#     reload is impossible — return nonzero WITHOUT touching the service,
#     print the by-hand recipe. The old process keeps running the old code
#     and old definition, a consistent pair; the caller rolls its worktree
#     back so disk does not sit ahead of the running process;
#   - bootstrap is retried (the documented first-bootstrap I/O race); if it
#     never succeeds the service is DOWN — hard error with the recovery
#     command. The caller must also roll back;
#   - after a successful reload, best-effort spot check that every
#     EnvironmentVariables KEY from the plist is present in the loaded
#     definition; a miss WARNS and withholds the sidecar so the next deploy
#     retries — the motivating bug (flag in plist, absent from the running
#     service) stays detectable instead of being latched as applied.
#
# usage: deploy_lib_restart_service TAG DOMAIN LABEL PLIST
#   DOMAIN like "gui/501" (no label); LABEL the service label; PLIST its file.
#   Callers under `set -e` must invoke it in a conditional and roll back their
#   worktree on failure (see deploy-mcp.sh).
# State dir override: UNITARES_DEPLOY_STATE_DIR (default ~/.unitares/deploy-state).

_deploy_lib_sha256() {
  # Portable content hash: macOS ships shasum, Linux CI sha256sum.
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "$1" | awk '{print $1}'
  elif command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}'
  else
    # No hash tool: print nothing; caller treats as "cannot determine" and
    # takes the reload path (reload is always-correct, just heavier).
    return 1
  fi
}

# Sidecar write is best-effort BY CONTRACT: at the points it is called the
# restart has already succeeded, so a write failure (unwritable state dir,
# disk full) must demote to "next deploy reloads unnecessarily" — never abort
# a deploy that already worked (a nonzero exit here would also HOLD every
# sibling service in a deploy-apply sweep). Always returns 0.
# The new hash is written beside the sidecar and renamed over it, so a failed
# write keeps the previous hash instead of leaving an empty file, which the
# next restart would read as "no baseline" and answer with a kickstart.
_deploy_lib_write_sidecar() {
  local tag="$1" state_dir="$2" sidecar="$3" sha="$4" tmp
  [[ -n "$sha" ]] || return 0
  tmp="$sidecar.tmp.$$"
  if ! mkdir -p "$state_dir" 2>/dev/null || [[ -d "$sidecar" ]] \
      || ! printf '%s' "$sha" > "$tmp" 2>/dev/null || ! mv -f "$tmp" "$sidecar" 2>/dev/null; then
    rm -f "$tmp" 2>/dev/null || true
    echo "[$tag] WARNING: could not record the plist-hash sidecar ($sidecar) — the next deploy will do an unnecessary reload." >&2
  fi
  return 0
}

_deploy_lib_label_gone() {
  ! launchctl print "$1" >/dev/null 2>&1
}

# Best-effort post-reload check that the loaded definition carries every
# EnvironmentVariables KEY the plist declares (keys only — one-directional, so
# launchd-injected entries like OSLogRateLimit can never false-positive it).
# Returns 1 only on a confirmed miss; any inability to determine (no python3,
# unparseable plist, empty print output) returns 0 — detection, not a gate.
_deploy_lib_env_keys_loaded() {
  local plist="$1" target="$2" keys out k missing=""
  command -v python3 >/dev/null 2>&1 || return 0
  keys="$(python3 -c 'import plistlib,sys;d=plistlib.load(open(sys.argv[1],"rb"));print("\n".join((d.get("EnvironmentVariables") or {}).keys()))' "$plist" 2>/dev/null || true)"
  [[ -n "$keys" ]] || return 0
  out="$(launchctl print "$target" 2>/dev/null || true)"
  [[ -n "$out" ]] || return 0
  while IFS= read -r k; do
    [[ -n "$k" ]] || continue
    printf '%s' "$out" | grep -F -q -- "$k" || missing="$missing $k"
  done <<< "$keys"
  if [[ -n "$missing" ]]; then
    echo "$missing"
    return 1
  fi
  return 0
}

# Explicit secrets-file selection must be present in launchd's cached job
# environment before kickstart: editing a plist alone does not update it.
# No selector means no requirement; installs that inject env directly stay valid.
# Read only plist metadata, never the selected file. Capture launchctl output
# without logging it (other environment entries can contain credentials).
# usage: deploy_lib_require_loaded_secrets_env TAG PLIST DOMAIN/LABEL
deploy_lib_require_loaded_secrets_env() {
  local tag="$1" plist="$2" target="$3" configured out
  if ! configured="$(python3 -c '
import plistlib, sys
try:
    with open(sys.argv[1], "rb") as source:
        env = plistlib.load(source).get("EnvironmentVariables", {})
    value = env.get("UNITARES_SECRETS_ENV", "")
    if not isinstance(value, str) or (value and not value.startswith("/")):
        raise ValueError()
    print("yes" if value else "no")
except Exception:
    sys.exit(1)
' "$plist" 2>/dev/null)"; then
    echo "[$tag] REFUSING: cannot validate the plist UNITARES_SECRETS_ENV selection for $target." >&2
    return 1
  fi
  [[ "$configured" == yes ]] || return 0
  if out="$(launchctl print "$target" 2>/dev/null)" && \
      printf '%s\n' "$out" | python3 -c '
import json, plistlib, sys
try:
    with open(sys.argv[1], "rb") as source:
        expected = plistlib.load(source)["EnvironmentVariables"]["UNITARES_SECRETS_ENV"]
    values = []
    in_env = False
    for line in sys.stdin:
        line = line.strip()
        if line == "environment = {":
            in_env = True
        elif in_env and line == "}":
            in_env = False
        elif in_env and "=>" in line:
            key, value = (part.strip() for part in line.split("=>", 1))
            if key == "UNITARES_SECRETS_ENV":
                if value.startswith(chr(34)):
                    value = json.loads(value)
                values.append(value)
    sys.exit(0 if values == [expected] else 1)
except Exception:
    sys.exit(1)
' "$plist" 2>/dev/null; then
    return 0
  fi
  echo "[$tag] REFUSING: $target has a missing or stale cached UNITARES_SECRETS_ENV selection." >&2
  echo "[$tag] Complete the controlled bootout/bootstrap of this job, then retry; kickstart does not reload its plist." >&2
  return 1
}

# ── Environment overlay ──────────────────────────────────────────────────────
# Write this deployment's external environment overlay into the live plist
# (apply_plist_env_overlay.py) ahead of deploy_lib_restart_service, so that a
# changed value is RELOADED, not only written. The restart reloads only on a
# hash MISMATCH; with no baseline yet it adopts the current hash and
# kickstarts, which would latch the overlaid plist as "already loaded" while
# the running definition still lacks the new keys. An existing baseline can
# also already equal the overlaid bytes: an operator who blanked an overlay
# key by hand and reloaded left the sidecar at the pre-edit hash, which is
# what the overlay writes back. So whenever the overlay changes the file it
# sets DEPLOY_LIB_FORCE_RELOAD=1, which deploy_lib_restart_service honours
# whatever the sidecar says. The change is detected with cksum (POSIX), so it
# holds without a sha256 tool too. It also records the PRE-overlay hash as the
# baseline, best-effort: if this deploy's reload then fails, the next deploy
# still sees a mismatch and reloads, even though the overlay no longer
# changes anything by then.
#
# The applier keeps the plist's pre-overlay bytes (its comments included) in
# the state dir before a change. A worktree rollback does not revert values
# already written: they are deployment configuration, not code.
#
# A required overlay failure aborts the deploy. Before mutation, record and
# verify the old hash so a failed reload remains detectable on the next run.
# The optional expected digest is passed to every read, including recovery
# checks, so an overlay replaced during deployment cannot inherit prior review.
# usage: deploy_lib_apply_env_overlay TAG LABEL PLIST OVERLAY APPLIER [EXPECTED_SHA256]
deploy_lib_apply_env_overlay() {
  local tag="$1" label="$2" plist="$3" overlay="$4" applier="$5"
  local expected_sha256="${6:-}"
  local digest_args=()
  [[ -z "$expected_sha256" ]] || digest_args=(--expected-sha256 "$expected_sha256")
  local state_dir sidecar before after before_sum after_sum status
  if [[ ! -f "$overlay" ]]; then
    echo "[$tag] ERROR: required environment overlay is missing or not a file ($overlay)." >&2
    return 1
  fi
  state_dir="${UNITARES_DEPLOY_STATE_DIR:-$HOME/.unitares/deploy-state}"
  sidecar="$state_dir/${label}.plist.sha256"
  before="$(_deploy_lib_sha256 "$plist" 2>/dev/null || true)"
  before_sum="$(cksum < "$plist" 2>/dev/null || true)"
  status=0
  python3 "$applier" --plist "$plist" --overlay "$overlay" \
    "${digest_args[@]+"${digest_args[@]}"}" --check || status=$?
  if [[ "$status" != 0 && "$status" != 3 ]]; then
    echo "[$tag] ERROR: cannot validate the required environment overlay." >&2
    return 1
  fi
  if [[ "$status" == 3 ]]; then
    # Refuse before changing the plist if retry state cannot be recorded.
    # Otherwise a later reload failure could be mistaken for first adoption.
    [[ -n "$before" ]] || { echo "[$tag] ERROR: cannot hash the pre-overlay plist." >&2; return 1; }
    _deploy_lib_write_sidecar "$tag" "$state_dir" "$sidecar" "$before"
    if [[ "$(cat "$sidecar" 2>/dev/null || true)" != "$before" ]]; then
      echo "[$tag] ERROR: cannot preserve the pre-overlay hash; plist unchanged." >&2
      return 1
    fi
  fi
  # A failure is reported, but the plist is compared either way: the applier
  # can fail after its write (a dead stdout pipe, an interrupt), and a written
  # change must still be reloaded.
  if ! python3 "$applier" --plist "$plist" --overlay "$overlay" \
    "${digest_args[@]+"${digest_args[@]}"}" --backup-dir "$state_dir"; then
    # A stdout failure after a complete write is harmless only when a
    # second read proves all required values are present.
    if ! python3 "$applier" --plist "$plist" --overlay "$overlay" \
      "${digest_args[@]+"${digest_args[@]}"}" --check; then
      echo "[$tag] ERROR: the required environment overlay was not applied." >&2
      return 1
    fi
  fi
  after="$(_deploy_lib_sha256 "$plist" 2>/dev/null || true)"
  after_sum="$(cksum < "$plist" 2>/dev/null || true)"
  if [[ "$before_sum" != "$after_sum" || ( -n "$before" && "$before" != "$after" ) ]]; then
    DEPLOY_LIB_FORCE_RELOAD=1
    [[ -z "$before" ]] || _deploy_lib_write_sidecar "$tag" "$state_dir" "$sidecar" "$before"
  fi
  return 0
}

deploy_lib_restart_service() {
  local tag="$1" domain="$2" label="$3" plist="$4"
  local state_dir sidecar cur_sha old_sha attempt err missing force refuse_unloaded known_unloaded
  state_dir="${UNITARES_DEPLOY_STATE_DIR:-$HOME/.unitares/deploy-state}"
  sidecar="$state_dir/${label}.plist.sha256"
  cur_sha="$(_deploy_lib_sha256 "$plist" 2>/dev/null || true)"
  old_sha="$(cat "$sidecar" 2>/dev/null || true)"
  # Set by deploy_lib_apply_env_overlay when it changed the plist this run:
  # reload whatever the sidecar says (it may not have been writable).
  force="${DEPLOY_LIB_FORCE_RELOAD:-0}"
  # Optional caller policy for operator-gated services (e.g. wave3a-handlers):
  # refuse rather than bootstrap when the job is not loaded in launchd.
  refuse_unloaded="${DEPLOY_LIB_REFUSE_UNLOADED:-0}"
  # Consume both one-restart requests before any return path. A deploy sweep
  # can restart another service in this same shell and must not inherit them.
  unset DEPLOY_LIB_FORCE_RELOAD DEPLOY_LIB_REFUSE_UNLOADED

  # Migration cutovers deliberately boot out both dialectic writers before
  # applying schema.  A subsequent normal deploy is the documented startup
  # path, so it must distinguish "loaded and stopped" from "not registered
  # with launchd": kickstart cannot load a booted-out LaunchAgent.  Detect
  # this before the hash fast paths; unchanged bytes or a missing sidecar do
  # not make kickstart valid for a known-unloaded job.
  known_unloaded=0
  if ! launchctl print "$domain/$label" >/dev/null 2>&1; then
    if [[ "$refuse_unloaded" == 1 ]]; then
      echo "[$tag] REFUSING: $label is not loaded in launchd — refusing to bootstrap an operator-gated service." >&2
      return 1
    fi
    known_unloaded=1
  fi

  # No hash tool: drift is undetectable — keep the old, reliable behavior and
  # say so, rather than reloading blind on every deploy.
  if [[ "$known_unloaded" != 1 && -z "$cur_sha" && "$force" != 1 ]]; then
    echo "[$tag] WARNING: no sha256 tool found — plist drift is NOT being detected; kickstarting." >&2
    deploy_lib_require_loaded_secrets_env "$tag" "$plist" "$domain/$label" || return 1
    launchctl kickstart -k "$domain/$label"
    return $?
  fi

  if [[ "$known_unloaded" != 1 && "$force" != 1 && -n "$old_sha" && "$cur_sha" == "$old_sha" ]]; then
    echo "[$tag] restarting $label (plist unchanged since last deploy restart — kickstart)"
    deploy_lib_require_loaded_secrets_env "$tag" "$plist" "$domain/$label" || return 1
    launchctl kickstart -k "$domain/$label"
    return $?
  fi

  # A missing baseline is not evidence the plist changed — adopt and kickstart
  # (see the policy comment above). Only a MISMATCH triggers the reload.
  if [[ "$known_unloaded" != 1 && "$force" != 1 && -z "$old_sha" ]]; then
    echo "[$tag] restarting $label (no plist baseline recorded — adopting the current hash; kickstart)"
    deploy_lib_require_loaded_secrets_env "$tag" "$plist" "$domain/$label" || return 1
    _deploy_lib_write_sidecar "$tag" "$state_dir" "$sidecar" "$cur_sha"
    launchctl kickstart -k "$domain/$label"
    return $?
  fi

  if [[ "$known_unloaded" == 1 ]]; then
    echo "[$tag] starting $label via BOOTSTRAP (service is not loaded — kickstart cannot register it)"
  else
    echo "[$tag] restarting $label via RELOAD (plist CHANGED since last deploy restart — kickstart would silently keep the old definition)"

    # A bootout refusal (launchd declining) is not fatal by itself — the
    # observed loaded-state below decides which path we are on. Under
    # refuse_unloaded=1, however, a failed bootout when the job is already gone
    # means the operator unloaded it before we could reload — refuse rather than
    # silently re-bootstrapping it.
    if [[ "$refuse_unloaded" == 1 ]]; then
      if ! launchctl bootout "$domain/$label" 2>/dev/null; then
        if ! launchctl print "$domain/$label" >/dev/null 2>&1; then
          echo "[$tag] REFUSING: $label was unloaded before reload — refusing to bootstrap an operator-gated service." >&2
          return 1
        fi
      fi
    else
      launchctl bootout "$domain/$label" 2>/dev/null || true
    fi

    # launchd tears the job down ASYNCHRONOUSLY: `print` keeps reporting it
    # (state = SIGTERMed) for seconds, and a bootstrap issued into that window
    # races the teardown and can leave the job unloaded entirely (observed and
    # first fixed in migrate-openai-gov-proxy.sh). Wait for the label to
    # actually leave the domain: 15 × 2s = 30s, past the default 20s
    # SIGTERM→SIGKILL grace of a plist with no ExitTimeOut.
    if ! deploy_lib_poll 15 2 _deploy_lib_label_gone "$domain/$label"; then
      # Still loaded after the full wait: bootout was refused or teardown is
      # wedged. The reload is impossible right now. REFUSE — do not kickstart a
      # half-torn-down job, do not report success for a deploy whose plist
      # change did not apply (this script's charter is exactly "never report a
      # false success"). The old process keeps running the old code and old
      # definition — a consistent pair — and the caller rolls its worktree back.
      echo "[$tag] REFUSING: $label is still loaded 30s after bootout — the reload cannot proceed." >&2
      echo "[$tag] The plist change did NOT take effect and the deploy did NOT complete. To apply it by hand:" >&2
      echo "[$tag]   launchctl bootout $domain/$label && sleep 2 && launchctl bootstrap $domain \"$plist\"" >&2
      return 1
    fi
  fi

  # Known-unloaded: bootstrap re-reads the plist. Retried because the first
  # bootstrap after a bootout has a documented I/O race. Diagnostics are
  # captured, not discarded — a malformed plist or permission error must
  # surface as itself, not as a generic outage.
  err=""
  for attempt in 1 2 3; do
    if err="$(launchctl bootstrap "$domain" "$plist" 2>&1)"; then
      deploy_lib_require_loaded_secrets_env "$tag" "$plist" "$domain/$label" || return 1
      if missing="$(_deploy_lib_env_keys_loaded "$plist" "$domain/$label")"; then
        _deploy_lib_write_sidecar "$tag" "$state_dir" "$sidecar" "$cur_sha"
      else
        echo "[$tag] WARNING: reload succeeded but these plist env keys are absent from the loaded definition:$missing" >&2
        echo "[$tag] WARNING: withholding the plist-hash sidecar so the next deploy retries the reload." >&2
      fi
      return 0
    fi
    if [[ "$attempt" -lt 3 ]]; then
      echo "[$tag] bootstrap attempt $attempt failed (first-bootstrap I/O race is documented — retrying)" >&2
      sleep 2
    fi
  done

  echo "[$tag] FAILED: $label is NOT loaded after bootout and bootstrap keeps failing — the service is DOWN." >&2
  echo "[$tag] last bootstrap error: ${err:-<none captured>}" >&2
  echo "[$tag] Recover with:" >&2
  echo "[$tag]   launchctl bootstrap $domain \"$plist\"" >&2
  return 1
}

# ── Log lines written since a byte offset ────────────────────────────────────
# usage: deploy_lib_log_size LOG            -> current size in bytes (0 if absent)
#        deploy_lib_log_grep_since LOG OFFSET ERE
# Prints the first line written after OFFSET that matches ERE; returns 0 if one
# matched, 1 otherwise. Take the size before a restart and grep after it, so a
# check reads only what the new process logged and never re-reports an old
# boot. Secret-free on purpose: a service can say it came up degraded in its
# own log even when its health endpoint needs a bearer.
deploy_lib_log_size() {
  if [[ -f "$1" ]]; then wc -c < "$1" | tr -d ' '; else echo 0; fi
}
deploy_lib_log_grep_since() {
  local log="$1" offset="$2" ere="$3"
  [[ -f "$log" ]] || return 1
  # Process substitution, not a pipe: under pipefail an early-exiting
  # `grep -m 1` SIGPIPEs tail and the pipeline would report no match.
  grep -m 1 -E "$ere" < <(tail -c "+$((offset + 1))" "$log")
}

# ── Bounded verify poll ──────────────────────────────────────────────────────
# usage: deploy_lib_poll ATTEMPTS INTERVAL_SECONDS CMD [ARGS...]
# Runs CMD every INTERVAL seconds up to ATTEMPTS times; returns 0 on the first
# success, 1 if it never succeeds. CMD is typically a verify function defined
# in the calling script (the probes are genuinely service-specific).
deploy_lib_poll() {
  local attempts="$1" interval="$2" i
  shift 2
  i=0
  while [[ "$i" -lt "$attempts" ]]; do
    sleep "$interval"
    if "$@"; then
      return 0
    fi
    i=$((i + 1))
  done
  return 1
}
