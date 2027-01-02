#!/usr/bin/env bash
# Restart-gate tests for deploy-orchestrator.sh. The production script runs
# unchanged against fixture Git; deploy-lib.sh and every command that could
# touch a service, database or build are replaced.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
SB="$(mktemp -d)"
trap 'rm -rf "$SB"' EXIT
export GIT_AUTHOR_NAME=test GIT_AUTHOR_EMAIL=test@example.invalid
export GIT_COMMITTER_NAME=test GIT_COMMITTER_EMAIL=test@example.invalid
PASS=0
out=""
ok() { PASS=$((PASS + 1)); printf 'PASS: %s\n' "$1"; }
fail() { printf 'FAIL: %s\n%s\n' "$1" "$out"; exit 1; }

REPO="$SB/source"
DEP="$SB/deploy"
STATE="$SB/state"
REV_FILE="$STATE/com.unitares.agent-orchestrator.running-rev"
export TEST_TRACE="$SB/trace"
mkdir -p "$SB/ops" "$REPO/elixir/agent_orchestrator" "$REPO/elixir/unitares_sdk" \
  "$REPO/scripts/ops" "$REPO/src/mcp_handlers/support"
cp "$ROOT/scripts/ops/deploy-orchestrator.sh" "$SB/ops/"
cat > "$SB/ops/deploy-lib.sh" <<'SH'
deploy_lib_acquire_lock() { :; }
deploy_lib_release_lock() { :; }
deploy_lib_require_plist_target() { :; }
deploy_lib_require_loaded_secrets_env() { :; }
deploy_lib_log_size() { echo 0; }
deploy_lib_log_grep_since() { return 1; }
deploy_lib_poll() { shift 2; "$@"; }
deploy_lib_ff_worktree() {
  DEPLOY_LIB_PREV="$(git -C "$3" rev-parse HEAD)"
  git -C "$3" merge -q --ff-only master
}
deploy_lib_restart_service() {
  local force="${DEPLOY_LIB_FORCE_RELOAD:-0}"
  local sidecar="${UNITARES_DEPLOY_STATE_DIR:-$HOME/.unitares/deploy-state}/$3.plist.sha256"
  unset DEPLOY_LIB_FORCE_RELOAD
  echo "restart:force=$force:$2/$3" >> "$TEST_TRACE"
  if [ "${TEST_RESTART_RC:-0}" = 0 ]; then
    mkdir -p "$(dirname "$sidecar")"
    printf 'baseline-hash\n' > "$sidecar"
  fi
  return "${TEST_RESTART_RC:-0}"
}
_deploy_lib_with_tree_lock() {
  echo "lock:$1:$2:${3:-}" >> "$TEST_TRACE"
  shift
  "$@"
}
SH

commit() {
  printf '%s\n' "$2" >> "$REPO/$1"
  git -C "$REPO" add .
  git -C "$REPO" -c commit.gpgsign=false commit -qm "$2"
}
git init -q -b master "$REPO"
printf 'sdk\n' > "$REPO/elixir/unitares_sdk/sdk.ex"
commit elixir/agent_orchestrator/app.ex base
git -C "$REPO" worktree add -q --detach "$DEP" HEAD

# Outside run()'s $(...): macOS bash 3.2 cannot parse `case` in there.
mix() {
  if [ "$1" = test ]; then
    if [ "${TEST_MIX_RC:-0}" = 0 ]; then
      if [ "${TEST_MIX_FORMAT:-result}" = classic ]; then
        printf '...\nFinished in 0.5 seconds\n283 tests, 0 failures\n'
      else
        printf '...\nFinished in 0.5 seconds\nResult: 283 passed\n'
      fi
    else
      printf '1) test failure detail\nResult: 282 passed, 1 failed\n'
    fi
    return "$TEST_MIX_RC"
  fi
}
launchctl() {
  case "$1" in
    list) echo com.unitares.agent-orchestrator ;;
    *) echo "raw-launchctl:$1" >> "$TEST_TRACE" ;;
  esac
}
curl() { printf '%s' "$TEST_HTTP"; }
export -f mix launchctl curl

# run MIX_TEST_RC HTTP_CODE [ARGS...]: sets rc and out, and empties the trace first.
run() {
  export TEST_MIX_RC="$1" TEST_HTTP="$2" TEST_RESTART_RC="${TEST_RESTART_RC:-0}"
  shift 2
  : > "$TEST_TRACE"
  rc=0
  out=$(
    UNITARES_REPO="$REPO" UNITARES_ORCHESTRATOR_DEPLOY="$DEP" \
      UNITARES_ORCHESTRATOR_PLIST="$SB/unused.plist" UNITARES_ORCHESTRATOR_LOG="$SB/unused.log" \
      UNITARES_DEPLOY_STATE_DIR="$STATE" \
      bash "$SB/ops/deploy-orchestrator.sh" "$@" 2>&1
  ) || rc=$?
}
restarted() { grep -q '^restart:' "$TEST_TRACE"; }
head_rev() { git -C "$DEP" rev-parse HEAD; }

run 0 401
[ "$rc" = 0 ] && restarted || fail 'no record did not restart'
grep -q '^restart:force=1:' "$TEST_TRACE" || fail 'missing plist baseline did not force initial reload'
! grep -q '^raw-launchctl:' "$TEST_TRACE" || fail 'restart bypassed deploy_lib_restart_service'
grep -q "lock:$(cd "$DEP" && pwd -P):mix:deps.get" "$TEST_TRACE" || fail 'mix deps.get did not use tree-lock wrapper'
grep -q "lock:$(cd "$DEP" && pwd -P):mix:compile" "$TEST_TRACE" || fail 'mix compile did not use tree-lock wrapper'
grep -q "lock:$(cd "$DEP" && pwd -P):mix:test" "$TEST_TRACE" || fail 'mix test did not use tree-lock wrapper'
[[ "$out" == *'tests OK (Result: 283 passed)'* ]] || fail 'passing test summary missing'
[[ "$out" != *'Finished in 0.5 seconds'* ]] || fail 'passing mix test dumped raw output'
[ "$(cat "$REV_FILE")" = "$(head_rev)" ] || fail 'healthy restart was not recorded'
ok 'with no recorded baseline it forces an initial reload via deploy_lib_restart_service, summarizes tests, and records it'

run 0 401
[ "$rc" = 0 ] && ! restarted || fail 'unchanged code restarted'
commit unrelated.txt other
run 0 401
[ "$rc" = 0 ] && ! restarted || fail 'unrelated commit restarted'
ok 'unchanged code and unrelated commits do not restart'

commit elixir/agent_orchestrator/app.ex change
before="$(cat "$REV_FILE")"
run 1 401
[ "$rc" != 0 ] && ! restarted || fail 'failing tests did not stop the restart'
[[ "$out" == *'1) test failure detail'* ]] || fail 'failing mix test hid error output'
[ "$(cat "$REV_FILE")" = "$before" ] || fail 'failed run was recorded as running'
[ "$(head_rev)" = "$(git -C "$REPO" rev-parse master)" ] || fail 'fixture did not fast-forward'
run 0 401
[ "$rc" = 0 ] && restarted || fail 'the run after a failure skipped the restart'
grep -q '^restart:force=0:' "$TEST_TRACE" || fail 'normal restart with existing baseline unexpectedly forced reload'
ok 'a run stopped after the fast-forward dumps test errors and retries via kickstart when baseline exists'

commit elixir/agent_orchestrator/app.ex unhealthy
run 0 000
[ "$rc" != 0 ] && [ ! -e "$REV_FILE" ] || fail 'unhealthy restart left a recorded revision'
run 0 401
[ "$rc" = 0 ] && restarted || fail 'unhealthy restart was not retried'
ok 'a restart that never answers is retried by the next run'

commit elixir/agent_orchestrator/app.ex bad
run 0 000
[ "$rc" != 0 ] || fail 'unhealthy restart reported success'
git -C "$REPO" -c commit.gpgsign=false revert --no-edit HEAD >/dev/null
run 0 401
[ "$rc" = 0 ] && restarted || fail 'reverting after a failed restart skipped the restart'
ok 'a revert to the last healthy code after a failed restart still restarts'

commit elixir/unitares_sdk/sdk.ex sdk-change
run 0 401
[ "$rc" = 0 ] && restarted || fail 'SDK change did not restart'
ok 'an SDK-only change restarts'

commit scripts/ops/orchestrator-profiles.py generator
run 0 401
[ "$rc" = 0 ] && restarted || fail 'launch-profile generator change did not restart'
commit src/mcp_handlers/support/codex_app_server_client.py client
run 0 401
[ "$rc" = 0 ] && restarted || fail 'launched client change did not restart'
commit src/other.py unrelated-python
run 0 401
[ "$rc" = 0 ] && ! restarted || fail 'unrelated Python change restarted'
ok 'launch-profile code restarts and unrelated Python does not'

out="$(env -u UNITARES_REPO -u UNITARES_ORCHESTRATOR_DEPLOY bash "$SB/ops/deploy-orchestrator.sh" --runtime-paths)" \
  || fail '--runtime-paths needs configuration'
case " $out " in
  *' elixir/agent_orchestrator '*' scripts/ops/orchestrator-profiles.py '*) ;;
  *) fail '--runtime-paths does not list what the orchestrator runs' ;;
esac
ok '--runtime-paths prints the list without any configuration'

echo 0123456789012345678901234567890123456789 > "$REV_FILE"
run 0 401
[ "$rc" = 0 ] && restarted || fail 'unresolvable record did not restart'
run 0 401 --force
[ "$rc" = 0 ] && restarted || fail '--force did not restart'
grep -q '^restart:force=1:' "$TEST_TRACE" || fail '--force did not request a full plist reload'
ok 'an unresolvable record restarts and --force requests a full plist reload'

TEST_MIX_FORMAT=classic run 0 401 --force
unset TEST_MIX_FORMAT
[ "$rc" = 0 ] && [[ "$out" == *'tests OK (283 tests, 0 failures)'* ]] \
  || fail 'classic ExUnit test summary was not parsed'
ok 'classic ExUnit summary line is parsed cleanly'

TEST_RESTART_RC=1 run 0 401 --force
TEST_RESTART_RC=0
[ "$rc" != 0 ] && [ ! -e "$REV_FILE" ] || fail 'restart failure did not fail and clear rev file'
run 0 401
[ "$rc" = 0 ] && restarted || fail 'failed restart was not retried on next run'
ok 'a failed deploy_lib_restart_service clears the running record and is retried next run'
printf 'test-deploy-orchestrator: %s passed\n' "$PASS"
