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
deploy_lib_require_plist_target() { :; }
deploy_lib_require_loaded_secrets_env() { :; }
deploy_lib_log_size() { echo 0; }
deploy_lib_log_grep_since() { return 1; }
deploy_lib_poll() { shift 2; "$@"; }
deploy_lib_ff_worktree() {
  DEPLOY_LIB_PREV="$(git -C "$3" rev-parse HEAD)"
  git -C "$3" merge -q --ff-only master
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
mix() { [ "$1" != test ] || return "$TEST_MIX_RC"; }
launchctl() {
  case "$1" in
    list) echo com.unitares.agent-orchestrator ;;
    *) echo "$1" >> "$TEST_TRACE" ;;
  esac
}
curl() { printf '%s' "$TEST_HTTP"; }
export -f mix launchctl curl

# run MIX_TEST_RC HTTP_CODE [ARGS...]: sets rc and out, and empties the trace first.
run() {
  export TEST_MIX_RC="$1" TEST_HTTP="$2"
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
restarted() { grep -q bootstrap "$TEST_TRACE"; }
head_rev() { git -C "$DEP" rev-parse HEAD; }

run 0 401
[ "$rc" = 0 ] && restarted || fail 'no record did not restart'
[ "$(cat "$REV_FILE")" = "$(head_rev)" ] || fail 'healthy restart was not recorded'
ok 'with no recorded revision it restarts once and records it'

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
[ "$(cat "$REV_FILE")" = "$before" ] || fail 'failed run was recorded as running'
[ "$(head_rev)" = "$(git -C "$REPO" rev-parse master)" ] || fail 'fixture did not fast-forward'
run 0 401
[ "$rc" = 0 ] && restarted || fail 'the run after a failure skipped the restart'
ok 'a run stopped after the fast-forward is retried by the next run'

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
ok 'an unresolvable record and --force both restart'
printf 'test-deploy-orchestrator: %s passed\n' "$PASS"
