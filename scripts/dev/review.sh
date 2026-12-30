#!/usr/bin/env bash
# review.sh — review this branch's PR diff and post the record the `review`
# status check reads. The review-side counterpart of test-cache.sh: one
# command, keyed on the diff, a no-op when that reviewer family already has a record.
#
#   ./scripts/dev/review.sh --reviewer claude    # choose based on this change's context
#   ./scripts/dev/review.sh --reviewer antigravity --agy-model claude-opus-5-5-high
#   UNITARES_REVIEWER=antigravity ./scripts/dev/review.sh
#   ./scripts/dev/review.sh                     # read existing review; no implicit provider
#   ./scripts/dev/review.sh --background --reviewer claude  # detach (standing App token); under unitares-github, background the outer command

#   ./scripts/dev/review.sh --fresh --reviewer claude  # re-review even if recorded
#   ./scripts/dev/review.sh --reviewer claude   # explicit choice also retries cooldown
#   ./scripts/dev/review.sh record FILE --reviewer-name NAME --independent
#   ./scripts/dev/review.sh dispose FILE        # dispositions for a FINDINGS record
#   ./scripts/dev/review.sh waive --reason TEXT --operator-approved  # operator only
#
# Semantics, record format and the CI half: scripts/dev/review_gate.py.
# Exit 0: completed/disposed. Exit 1: findings need author action.
# Exit 2: unavailable/incomplete review; report an explicit unreviewed handoff.
# Exit 3: a review passed, but a security-sensitive diff still needs a second
#         model family; run one of the --fresh --reviewer commands it prints.

set -euo pipefail

PROJECT_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$PROJECT_ROOT"

if [[ "${1:-}" == local ]]; then
    shift
    exec python3 scripts/dev/review_local.py "$@"
fi

BACKGROUND=false
REVIEWER_TAG=""
PREV_REVIEWER=false
ARGS=()
for a in "$@"; do
    if [[ "$PREV_REVIEWER" == true ]]; then
        REVIEWER_TAG="$a"
        PREV_REVIEWER=false
    fi
    case "$a" in
        --background) BACKGROUND=true ;;
        --reviewer) PREV_REVIEWER=true; ARGS+=("$a") ;;
        --reviewer=*) REVIEWER_TAG="${a#--reviewer=}"; ARGS+=("$a") ;;
        *) ARGS+=("$a") ;;
    esac
done

case "${ARGS[0]:-}" in
    record|dispose|waive|key|sweep) CMD=("${ARGS[@]}") ;;
    *) CMD=(review "${ARGS[@]+"${ARGS[@]}"}") ;;
esac

if [[ "$BACKGROUND" == true ]]; then
    if [[ "${CMD[0]}" != "review" ]]; then
        echo "review_gate: --background is only supported for the review subcommand" >&2
        exit 2
    fi
    if [[ "${UNITARES_GITHUB_CHILD:-}" == "1" ]]; then
        echo "review_gate: --background cannot detach inside unitares-github (exiting revokes the per-command App token before the review finishes). Run unitares-github itself in the background instead." >&2
        exit 2
    fi
    # Validate PR resolution, App posting credentials, and reviewer selection
    # synchronously before detaching so unwrapped user-login refusals never
    # fail silently after printing "running in background".
    python3 scripts/dev/review_gate.py "${CMD[@]}" --preflight
    mkdir -p .review-cache
    SAFE_TAG="$(printf '%s' "$REVIEWER_TAG" | tr -cd 'A-Za-z0-9_.-')"
    base=".review-cache/review-$(date +%Y%m%d-%H%M%S)${SAFE_TAG:+-${SAFE_TAG}}"
    log="${base}.log"
    if ! ( set -o noclobber; : >"$log" ) 2>/dev/null; then
        if [[ ! -e "$log" ]]; then
            : >"$log"
            exit 1
        fi
        n=2
        while ! ( set -o noclobber; : >"${base}-${n}.log" ) 2>/dev/null; do
            if [[ ! -e "${base}-${n}.log" ]]; then
                : >"${base}-${n}.log"
                exit 1
            fi
            if (( n >= 1000 )); then
                echo "review_gate: could not allocate a unique log file under .review-cache (exceeded ${base}-1000.log)" >&2
                exit 1
            fi
            n=$((n + 1))
        done
        log="${base}-${n}.log"
    fi
    # nohup + setsid-equivalent: the review must outlive the shell (and the
    # agent session) that shipped the PR. Its record lands on the PR itself.
    nohup python3 scripts/dev/review_gate.py "${CMD[@]}" >"$log" 2>&1 </dev/null &
    echo "[review] running in background (pid $!) — log: $log"
    echo "[review] the record posts to the PR; the \`review\` check turns green when it is clean"
    echo "[review] (a security-sensitive diff needs clean reviews from two model families; run review.sh in the foreground to see what is missing)"
    exit 0
fi

exec python3 scripts/dev/review_gate.py "${CMD[@]}"
