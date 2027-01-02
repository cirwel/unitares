#!/usr/bin/env bash
# Deploy the BEAM agent orchestrator (com.unitares.agent-orchestrator, :8789)
# from its DEDICATED worktree ~/projects/unitares-orchestrator-deploy.
#
# Why this service was outside the sweep until now: it is the one BEAM service
# NOT pinned to unitares-deploy. That is deliberate — pinning it there would
# couple every orchestrator restart to gov-mcp's migration cadence — but the
# cost was that deploy-status.sh never listed it and deploy-apply.sh could not
# reach it, so its drift was invisible and every deploy was hand-rolled from
# memory. This script brings it under the same lock / plist-preflight / ff
# contract as the other five.
#
# THREE THINGS THIS SERVICE DOES DIFFERENTLY — all load-bearing:
#
# 1. RESTART ONLY WHEN ITS OWN CODE CHANGED. The worktree tracks all of master,
#    but the orchestrator only runs what RUNTIME_PATHS below lists: its own
#    app, the SDK it compiles in, and the Python its launch profiles are
#    generated from and point at. A restart is genuine risk here (see 2) and "N commits behind"
#    is NOT evidence the orchestrator needs one. So the ff always runs — keeping
#    `behind` a real signal instead of permanent noise — but the restart is
#    gated on that code differing from the revision this script last saw come up
#    healthy (RUNNING_REV_FILE), NOT from the pre-ff HEAD: the ff precedes the
#    migration, compile and test steps, so if one of those stops a run, the next
#    ff is empty and a pre-ff comparison would skip the restart from then on.
#    --force overrides.
#
# 2. Plist-aware restart via deploy_lib_restart_service. When a recorded plist
#    hash sidecar matches, kickstart -k restarts the process cleanly without
#    unloading the job. When no baseline exists yet, the plist changed, --force
#    is passed, or the service is unloaded, it performs a waited bootout ->
#    label-gone poll -> retried bootstrap with stderr diagnostics so plist edits
#    actually load without tripping launchd's unwaited-bootout I/O race.
#
# 3. /health is bearer-gated, so an unauthenticated 401 IS the success signal.
#    Verifying with `curl -f` would report a healthy service as broken. The
#    check stays unauthenticated on purpose — a deploy script should not need a
#    secret to confirm a process is serving.
#
# 4. A serving orchestrator can still be degraded. Keyed spawns (an
#    Idempotency-Key header, which the dialectic dispatch sends) fail closed
#    with idempotency_unavailable when the durable ledger has no database URL
#    (docs/operations/agent-orchestrator-idempotency.md). The authenticated
#    /v1/health reports it, but per note 3 this script reads no secret, so it
#    reads what the new process wrote to its own log instead and WARNS. It does
#    not fail the deploy: unkeyed spawns still work, and the fix is config.
#    Shipped 2026-08-28 (#1953); first noticed 2026-10-02, five weeks later,
#    because nothing between "deploy OK" and a refused spawn said so.
#
# No lease-plane nudge: that exists because ff-ing the SHARED unitares-deploy
# tree moves source under other running BEAM nodes. This worktree is this
# service's alone, so there is nothing else to disturb.
set -euo pipefail

APP_SUBDIR="elixir/agent_orchestrator"
# What the orchestrator runs from. start.sh generates the launch profiles with
# orchestrator-profiles.py at every start, so a change there or in the modules it
# imports needs a restart as much as an Elixir change does. The programs the
# profiles launch are listed with the folders their helpers live in; each launch
# reads those from disk, and listing them keeps this worktree from lagging.
# Not covered: the server modules the dialectic reviewer reaches through package
# imports (most of src/), which would restart the node on nearly every commit.
# They arrive with the next fast-forward and need no restart.
# --runtime-paths prints the list for a deployment inventory's subdir column.
# tests/test_orchestrator_runtime_paths.py checks it against the code. One token
# per entry, no globs: deploy-status.sh word-splits the list.
RUNTIME_PATHS=(
  "$APP_SUBDIR"
  elixir/unitares_sdk
  scripts/ops/orchestrator-profiles.py
  src/__init__.py
  src/dialectic_reviewer_config.py
  src/inference_config.py
  src/local_inference_env.py
  src/trusted_networks.py
  src/mcp_handlers/support
  agents/common
  agents/dialectic_reviewer
  agents/sdk/src
  docs/operations/adopt-lane-brief.md
)
if [ "$#" = 1 ] && [ "$1" = --runtime-paths ]; then
  echo "${RUNTIME_PATHS[*]}"
  exit 0
fi

REPO="${UNITARES_REPO:?set the source repository path}"
DEPLOY="${UNITARES_ORCHESTRATOR_DEPLOY:?set the dedicated deployment worktree path}"
LABEL="com.unitares.agent-orchestrator"
PLIST="${UNITARES_ORCHESTRATOR_PLIST:-$HOME/Library/LaunchAgents/$LABEL.plist}"
PORT="${AGENT_ORCHESTRATOR_HTTP_PORT:-8789}"
LOG="${UNITARES_ORCHESTRATOR_LOG:-$HOME/Library/Logs/unitares-agent-orchestrator.log}"
RUNNING_REV_FILE="${UNITARES_DEPLOY_STATE_DIR:-$HOME/.unitares/deploy-state}/$LABEL.running-rev"
UID_NUM="$(id -u)"
TAG="deploy-orch"

FORCE=0
SKIP_TESTS=0
# --apply-migrations: apply pending DB migrations as part of the deploy (or set
# UNITARES_DEPLOY_APPLY_MIGRATIONS=1). Default is detect-and-refuse on a gap,
# matching deploy-mcp.sh — DDL stays a deliberate, opt-in action.
APPLY_MIGRATIONS="${UNITARES_DEPLOY_APPLY_MIGRATIONS:-0}"
for a in "$@"; do
  case "$a" in
    --force) FORCE=1 ;;
    --skip-tests) SKIP_TESTS=1 ;;
    --apply-migrations) APPLY_MIGRATIONS=1 ;;
    -h|--help) sed -n '2,40p' "$0"; exit 0 ;;
    *) echo "unknown arg: $a" >&2; exit 2 ;;
  esac
done

export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:$PATH"

# shellcheck source=deploy-lib.sh
. "$(cd "$(dirname "$0")" && pwd)/deploy-lib.sh"

deploy_lib_acquire_lock "$TAG" "$DEPLOY"
ORCH_TEST_LOG=""
_orch_cleanup() {
  if [ -n "${ORCH_TEST_LOG:-}" ]; then
    rm -f "$ORCH_TEST_LOG"
  fi
  if declare -F deploy_lib_release_lock >/dev/null 2>&1; then
    deploy_lib_release_lock
  fi
}
trap _orch_cleanup EXIT

# The plist must already point at the dedicated worktree. Refuse loudly rather
# than deploy a tree the running service does not load from — restarting the
# orchestrator while it loads from somewhere else is exactly the false-success
# ("deployed!" but the old code is still serving) these preflights exist for.
deploy_lib_require_plist_target "$TAG" "$PLIST" "$DEPLOY/$APP_SUBDIR" \
  --require-exists \
  --allow-env UNITARES_ORCHESTRATOR_ALLOW_DEV \
  --recipe "[$TAG]   /usr/libexec/PlistBuddy -c \"Set :WorkingDirectory $DEPLOY/$APP_SUBDIR\" \"$PLIST\"
[$TAG]   (then launchctl bootout + bootstrap — kickstart will NOT re-read it)"

# --detach: `master` is checked out in unitares-deploy, and git permits one
# branch checkout per repo, so this tree must be detached at origin/master.
deploy_lib_ff_worktree "$TAG" "$REPO" "$DEPLOY" --detach
NOW="$(git -C "$DEPLOY" rev-parse HEAD)"

# Did the orchestrator's OWN code move since it last came up healthy? No diff =>
# the running node is already on this code and a restart buys nothing but risk.
# With no record, or one git cannot resolve, what is running is unknown:
# restart and record it. `git diff --quiet` is non-zero for "differs" and for
# "bad revision", so both restart.
RUNNING="$(cat "$RUNNING_REV_FILE" 2>/dev/null || true)"
CODE_CHANGED=1
if [ -n "$RUNNING" ] \
  && git -C "$DEPLOY" diff --quiet "$RUNNING" "$NOW" -- "${RUNTIME_PATHS[@]}" 2>/dev/null; then
  CODE_CHANGED=0
fi

if [ "$CODE_CHANGED" = 0 ] && [ "$FORCE" = 0 ]; then
  echo "[$TAG] nothing it runs from changed since the running revision (${RUNNING:0:8}..${NOW:0:8}) — NOT restarting."
  echo "[$TAG] (commit distance on the shared history is not evidence it is stale; --force restarts anyway.)"
  # The lock releases via deploy-lib's EXIT trap; do not release it by hand.
  exit 0
fi
echo "[$TAG] restart needed: last healthy revision ${RUNNING:-not recorded}, deploying ${NOW:0:8}"

# ── Migration preflight (gate, not silent) ───────────────────────────────────
# This service is deliberately NOT pinned to the shared unitares-deploy worktree
# (see the header) — but being outside that worktree removed it from
# deploy-mcp.sh's migration gate WITHOUT removing its dependency on the
# governance DB schema. On 2026-08-28 a sweep restarted the orchestrator on code
# expecting orchestration.spawn_idempotency (migration 068, #1942) while that
# table did not exist; deploy-mcp.sh refused for the same gap in the same run,
# so gov-mcp was protected and this service was not. Migration 068 exists
# specifically to serve orchestrator code, so orchestrator changes and
# governance-DB migrations will keep arriving together.
#
# The check runs from THIS worktree's own manifest against the live DB, so the
# decoupling is preserved: it verifies the database it actually talks to, not
# gov-mcp's release cadence.
MIGRATE="$DEPLOY/scripts/dev/apply_migrations.py"
MIGRATE_DBURL=()
[[ -n "${UNITARES_DEPLOY_DB_URL:-}" ]] && MIGRATE_DBURL=(--db-url "$UNITARES_DEPLOY_DB_URL")
# Expand with ${arr[@]+"${arr[@]}"}: on macOS bash 3.2 a bare "${empty[@]}"
# trips `set -u` and aborts the deploy (the #951/#960 footgun).
if [[ -f "$MIGRATE" ]]; then
  echo "[$TAG] migration preflight: is the live DB in sync with this worktree's manifest?"
  if ! python3 "$MIGRATE" --check "${MIGRATE_DBURL[@]+"${MIGRATE_DBURL[@]}"}"; then
    if [[ "$APPLY_MIGRATIONS" == 1 ]]; then
      echo "[$TAG] applying pending migrations (operator opt-in) BEFORE restart"
      if ! python3 "$MIGRATE" --apply "${MIGRATE_DBURL[@]+"${MIGRATE_DBURL[@]}"}" \
         || ! python3 "$MIGRATE" --check "${MIGRATE_DBURL[@]+"${MIGRATE_DBURL[@]}"}"; then
        echo "[$TAG] FAILED — migrations did not reach sync; NOT restarting." >&2
        exit 1
      fi
    else
      echo "[$TAG] REFUSING: the live DB is not in sync with this worktree's migration manifest." >&2
      echo "[$TAG] Restarting now would bring up code expecting an unapplied schema (the 068 case above)." >&2
      echo "[$TAG] The orchestrator keeps running its current code — a consistent pair — and this deploy did NOT complete." >&2
      echo "[$TAG] Then either apply the gap and re-deploy:" >&2
      echo "[$TAG]     python3 $MIGRATE --apply" >&2
      echo "[$TAG]   or re-run this deploy with migrations applied automatically:" >&2
      echo "[$TAG]     $0 --apply-migrations" >&2
      exit 1
    fi
  fi
fi

# Mix's Elixir compiler can touch tracked source files during cyclic builds,
# which fails under OS-locked deploy worktrees (deploy-tree-lock). Run mix
# inside the unlock lease when deploy-lib provides the wrapper.
_orchestrator_mix() {
  local mix_env="$1" deploy_abs
  shift
  deploy_abs="$(cd "$DEPLOY" && pwd -P)" || return 1
  (
    cd "$deploy_abs/$APP_SUBDIR" || exit 1
    if [ -n "$mix_env" ]; then
      export MIX_ENV="$mix_env"
    fi
    if declare -F _deploy_lib_with_tree_lock >/dev/null 2>&1; then
      _deploy_lib_with_tree_lock "$deploy_abs" mix "$@"
    else
      mix "$@"
    fi
  )
}

echo "[$TAG] compiling (surfaces a build error while the OLD node is still serving)"
_orchestrator_mix prod deps.get
_orchestrator_mix prod compile
if [ "$SKIP_TESTS" = 0 ]; then
  echo "[$TAG] running the orchestrator test suite before touching the live node"
  ORCH_TEST_LOG="$(mktemp "${TMPDIR:-/tmp}/deploy-orch-test.XXXXXX" 2>/dev/null || true)"
  if [ -n "$ORCH_TEST_LOG" ]; then
    test_rc=0
    _orchestrator_mix "" test >"$ORCH_TEST_LOG" 2>&1 || test_rc=$?
    if [ "$test_rc" -ne 0 ]; then
      cat "$ORCH_TEST_LOG" >&2
      rm -f "$ORCH_TEST_LOG"
      ORCH_TEST_LOG=""
      echo "[$TAG] FAILED — orchestrator test suite failed (exit $test_rc); NOT restarting." >&2
      exit "$test_rc"
    fi
    test_matches="$(grep -E '(^[[:space:]]*Result:|^[0-9]+ tests?,)' "$ORCH_TEST_LOG" || true)"
    rm -f "$ORCH_TEST_LOG"
    ORCH_TEST_LOG=""
    test_summary="$(printf '%s\n' "$test_matches" | tail -n 1 | sed 's/^[[:space:]]*//')"
    if [ -n "$test_summary" ]; then
      echo "[$TAG] tests OK ($test_summary)"
    else
      echo "[$TAG] tests OK"
    fi
  else
    _orchestrator_mix "" test
  fi
fi

# Plist-aware restart: kickstart when the plist is unchanged, or waited
# bootout + label-gone poll + retried bootstrap when it changed or is unloaded.
echo "[$TAG] restarting $LABEL"
LOG_OFFSET="$(deploy_lib_log_size "$LOG")"
# From here the old revision is no longer what is running. Without this, a failed
# restart followed by a revert to that revision's code would diff empty and skip.
rm -f "$RUNNING_REV_FILE"
if [ "$FORCE" = 1 ]; then
  # --force is the documented recipe after editing env/config (see idempotency
  # warning below), so force a full plist reload rather than a kickstart.
  DEPLOY_LIB_FORCE_RELOAD=1
else
  # With no recorded baseline sidecar yet, force an initial reload so an
  # unapplied pre-existing plist edit cannot be permanently adopted by kickstart.
  plist_baseline="${UNITARES_DEPLOY_STATE_DIR:-$HOME/.unitares/deploy-state}/$LABEL.plist.sha256"
  if [ ! -s "$plist_baseline" ]; then
    echo "[$TAG] No orchestrator plist baseline — forcing an initial reload so the baseline matches launchd."
    DEPLOY_LIB_FORCE_RELOAD=1
  fi
fi
if ! deploy_lib_restart_service "$TAG" "gui/$UID_NUM" "$LABEL" "$PLIST"; then
  echo "[$TAG] FAILED — orchestrator restart did not complete (see above)." >&2
  exit 1
fi

# Verify: registered with launchd AND answering on the port. 401 is the healthy
# answer for this bearer-gated endpoint (see header note 3).
verify_orchestrator() {
  launchctl list 2>/dev/null | grep -q "$LABEL" || return 1
  local code
  code="$(curl -s -m 2 -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/health" 2>/dev/null)" || return 1
  case "$code" in 200|401|403) return 0 ;; *) return 1 ;; esac
}

if deploy_lib_poll 20 3 verify_orchestrator; then
  # Only here: an earlier exit leaves the old record, or none, so the next run retries.
  { mkdir -p "$(dirname "$RUNNING_REV_FILE")" && printf '%s\n' "$NOW" > "$RUNNING_REV_FILE"; } \
    || echo "[$TAG] WARN — could not write $RUNNING_REV_FILE; the next deploy may restart again." >&2
  echo "[$TAG] OK — orchestrator serving on :$PORT from $DEPLOY @ $(git -C "$DEPLOY" rev-parse --short HEAD)"
  # Note 4. The not-configured warning is logged at boot, before the port
  # answers, so it is already there; a configured-but-unreachable database
  # shows up only once a reserve or the minute sweep runs.
  if idem_line="$(deploy_lib_log_grep_since "$LOG" "$LOG_OFFSET" \
      'durable idempotency database is not configured|orchestrator idempotency .*(unavailable|failed|exited)')"; then
    echo "[$TAG] WARN — orchestrator is serving, but keyed spawns will fail closed:" >&2
    echo "[$TAG]     $idem_line" >&2
    echo "[$TAG] Set AGENT_ORCHESTRATOR_DATABASE_URL (or GOVERNANCE_DATABASE_URL / DB_POSTGRES_URL)" >&2
    echo "[$TAG] where start.sh reads it, then re-run with --force." >&2
    echo "[$TAG] See docs/operations/agent-orchestrator-idempotency.md." >&2
  fi
else
  echo "[$TAG] FAILED — orchestrator did not answer on :$PORT after restart." >&2
  echo "[$TAG] Check: launchctl list | grep $LABEL ; tail ~/Library/Logs/unitares-agent-orchestrator.log" >&2
  exit 1
fi
