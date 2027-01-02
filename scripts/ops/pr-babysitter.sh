#!/usr/bin/env bash
# pr-babysitter.sh — a label-driven merge queue for strict branch protection.
#
# master requires its checks to pass on a branch that is up to date with it
# (`strict`), so every merge re-dirties every other open PR. GitHub's own merge
# queue would handle this at the root, but it is unavailable on a user-owned
# repo (verified 2026-08-02: the rulesets API 422s on the merge_queue rule
# type); in `cirwel/unitares`, all seven required checks — including
# `.github/workflows/codeql.yml` — now carry `merge_group` triggers.
#
# With auto-merge set, GitHub updates an armed PR's branch itself when the base
# moves, but not reliably and not for every armed PR at once: on 2026-09-27 it
# updated one of two armed PRs 43 s and 101 s after master moved, and left the
# other for this script's previous version to update minutes later. Arming
# many PRs at once and updating them all (what this script used to do) re-runs
# CI on every armed PR after each merge, roughly N²/2 runs to land N.
#
# This script keeps exactly one PR armed at a time. Each tick:
#   1. Tidy the slot. An armed PR carrying the approval label that has become
#      CONFLICTING, whose checks failed on its current head, or that has a check
#      that requires action, is disarmed so it stops holding the slot; its label
#      stays, so it returns to the queue.
#   2. Pin the head each newly labelled PR is at (see below), every tick,
#      whether or not the slot is free.
#   3. If a PR is still armed, it holds the slot. After step 1 that can only be
#      the queue's own arm, or an operator's arm on a PR labelled
#      operator-armed (PR_QUEUE_OPERATOR_ARMED_LABEL): step 1 disarms every
#      other arm the queue did not make.
#      If it is BEHIND and neither the base nor its arming has moved for
#      PR_QUEUE_BASE_GRACE_MIN minutes, GitHub's updater has not acted: a PR
#      this script armed is disarmed and updated (step 4 re-arms it), one
#      armed by hand is only updated. Then stop.
#   4. Otherwise walk the queue in the order the label was applied and arm the
#      first PR that can go: its head still the one the approval covers, no
#      open "merge after #N" dependency, MERGEABLE, no check needing approval.
#      A BEHIND head of queue is updated first, unarmed, and armed on a later
#      tick once the updated head re-validates. It is armed with
#      --match-head-commit on that head.
#      A PR whose checks failed on an up-to-date head gets its failed Actions
#      jobs re-run once (marked by the retried label); after that it is skipped
#      until someone removes that label. A re-run that GitHub refuses to start
#      leaves the retry unspent, up to PR_QUEUE_RERUN_TRIES ticks on one head;
#      after that the label stays on, since each try adds two label events to
#      the PR and past a few hundred GitHub stops showing it new ones (#3036).
#      Positively classified unassigned macOS runner starvation
#      (scripts/ops/classify_infra_failure.py) is handled in a separate
#      exponential-backoff lane (up to PR_QUEUE_INFRA_RETRY_MAX unlabelled
#      attempts per approval/declaration lineage, including recovery when the
#      retried label is already present) and yields the slot while pending or
#      backing off.
#
# The approval label is the merge decision. The authorized delivery owner applies
# it when entering the queue, at readiness or after a later verified grant and
# validation: the opening owner, a completed stuck-queue adopter, or the named
# operator-assigned successor with explicit queue-entry authority and
# the verified grant/acceptance recorded on the PR (AGENTS.md / CLAUDE.md).
# Prior authors remain credited in the PR body; the squash commit uses the
# terminal signature. Another agent may not self-assign authority.
# This script checks label/head coverage, not the human origin of a handover.
# The maintainer vetoes by removing the label. It approves the PR as it stood when the label went on. The
# script pins the head and diff fingerprint it first sees under a label
# (STATE_FILE); a later head stays covered while the diff is unchanged across a
# GitHub base update, or when scripts/ops/verify_clean_base_merge.py proves a
# chain of clean two-parent merges onto the base branch with zero edits or
# conflict resolutions (the verifier also refuses distinct-content 3-way
# overlaps on second_family_paths). Any other
# commit or diff change is stale
# until the label is removed and re-added, which pins afresh. A label is pinned only if
# the script sees it within PR_QUEUE_PIN_WINDOW_MIN of going on. An older one
# with no pin (the script was down, or its state lost) is pinned late only when
# GitHub's own record shows this head was already the PR's head before the
# label and nothing has moved it since (late_pin_proof); otherwise it must be
# removed and re-added. The
# residual gap: a commit made before the label but pushed before the script
# first sees it (normally the next tick, never beyond that window) is pinned
# as approved. A late pin does not have that gap, since the review gate must
# have seen the head before the label.
#
# Threat model. The pin catches honest mistakes: an agent pushing a follow-up
# after the PR was approved, or a stale branch changing under the label.
# It is not a security boundary against a deliberately hostile agent, and does
# not try to be: every actor here authenticates as the same GitHub account, so
# such an agent could apply the label itself, or run `gh pr merge --auto`,
# with nothing technical to stop it. Hardening the fingerprint against forged
# history (an edit moved to another spot with identical context, backdated or
# GitHub-imitating commit metadata) would not close that door, so it is out of
# scope; the guard against a hostile agent is who holds the credentials.
#
# Declared readiness. A delivery owner whose session will not be there when CI
# and review finish may label its own draft PR_QUEUE_READY_LABEL
# (`ready-when-validated`): "mark this ready and queue it once it validates".
# The declaration is the owner's; the script only carries it out (step 0). It
# pins the declared head and diff fingerprint exactly as an approval is pinned,
# asks for the review a draft does not otherwise get, and promotes the PR
# (ready, approval label on, declaration label off) only when that same content
# has no failing, pending or parked check and its `review` check has passed.
# Review is always required on this route, whatever PR_QUEUE_REQUIRED_CHECKS
# says: nobody is watching, so an unreviewed draft must not slide through. A
# push after the declaration lapses it until the label is removed and re-added.
#
# Governance-sensitive diffs (operator rulings, 2026-11-16 and 2026-11-29). A
# diff matching scripts/dev/governance_sensitivity_manifest.tsv, or a PR
# labelled governance-sensitive, used to be left for the operator to merge by
# hand. The operator no longer merges, so the queue may land one once these hold:
#   - the diff touches a review_policy.json second_family_paths file and its
#     `review` check has passed on the current head (two model families).
# The 2026-11-16 ruling also required an `Expected effect:` line on pause and
# verdict rates in the body, and a 24-hour operator veto window after the
# approval label went on. The 2026-11-29 ruling ("agents can land", after green
# CI and two-family review) dropped both, since the operator takes no PR
# actions. PR_QUEUE_REQUIRE_EFFECT=1 and PR_QUEUE_VETO_WINDOW_MIN=<minutes>
# restore them; removing the label is still a veto at any time before merge.
# A PR the queue will not arm is landed directly by an agent after the same
# CI and two-family review (hand_lander, below), not left for the operator.
# A PR waiting on an effect line or a window is skipped, not waited for,
# so it never holds the slot. The manifest, its checker and its CI workflow stay hand-merge only
# (HAND_MERGE_ONLY_PATHS), and a 300+-file compare, a matched file with no
# patch, an unreadable review policy, or an unreadable label time is hand-merge
# too. Transient base/manifest or compare read failures retry once in-tick and
# hold quietly (disarming an armed PR without letting another jump it) until the
# PR_QUEUE_UNREADABLE_TICKS-th consecutive failing tick (default 3), when an
# unreadable manifest fails the tick (exit 1) and an unreadable PR compare posts
# one hand-merge notice and skips so later PRs keep landing.
# PR_QUEUE_SENSITIVE_DELEGATED=0 restores the old rule: never armed.
# Like the pin above, the veto window is a convention among
# cooperating agents, not a boundary against one that shares the login.
#
# Deliberately out of scope — these stay human or session judgment:
#   - readying a draft its owner has not declared (the draft→ready mark is the
#     authorized delivery owner's gate; silence, age and green checks are not it),
#   - resolving conflicts,
#   - arming anything that does not carry the label, or that targets a branch
#     other than PR_QUEUE_BASE (a stacked PR runs no CI; arming it merges it).
set -uo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# The engine has no deployment selected. Host wrappers provide their own
# repository/base and preserve any existing queue-state location.
REPO="${PR_BABYSITTER_REPO:?Set PR_BABYSITTER_REPO to the repository this queue owns}"
BASE="${PR_QUEUE_BASE:?Set PR_QUEUE_BASE to the protected base branch}"
LABEL="${PR_QUEUE_LABEL:-approved-to-merge}"
READY_LABEL="${PR_QUEUE_READY_LABEL:-ready-when-validated}"
REVIEW_REQUEST_LABEL="${PR_QUEUE_REVIEW_REQUEST_LABEL:-review-requested}"
REVIEW_HOLD_LABEL="${PR_QUEUE_REVIEW_HOLD_LABEL:-no-auto-review}"
# Explicit holds. A PR carrying any of these is not armed, and is disarmed if
# the queue armed it; its approval stays, so it returns in turn once the hold
# comes off. Removing the approval withdraws it; a hold only pauses it.
HOLD_LABELS="${PR_QUEUE_HOLD_LABELS-automerge-hold no-auto-merge}"
held() {  # <pr-json> -> the hold label it carries, if any
  local l
  for l in $HOLD_LABELS; do
    jq -e --arg l "$l" 'any(.labels[]?; .name == $l)' <<<"$1" >/dev/null && { echo "$l"; return 0; }
  done
  return 1
}
# A declared draft carrying any of these is left alone, for the same reason.
READY_HOLD_LABELS="${PR_QUEUE_READY_HOLD_LABELS-$HOLD_LABELS}"
RETRIED_LABEL="${PR_QUEUE_RETRIED_LABEL:-merge-retried}"
RERUN_TRIES="${PR_QUEUE_RERUN_TRIES:-3}"
INFRA_RETRY_MAX="${PR_QUEUE_INFRA_RETRY_MAX:-4}"
INFRA_RETRY_BACKOFF_MIN="${PR_QUEUE_INFRA_RETRY_BACKOFF_MIN:-20}"
BASE_GRACE_MIN="${PR_QUEUE_BASE_GRACE_MIN:-3}"
STALL_WARN_MIN="${PR_QUEUE_STALL_WARN_MIN:-90}"
OPAQUE_BLOCK_GRACE_MIN="${PR_QUEUE_OPAQUE_BLOCK_GRACE_MIN:-90}"
DEPENDABOT_OPAQUE_BLOCK_GRACE_MIN="${PR_QUEUE_DEPENDABOT_OPAQUE_BLOCK_GRACE_MIN:-15}"
PIN_WINDOW_MIN="${PR_QUEUE_PIN_WINDOW_MIN:-15}"
# Oldest label (minutes) that may still be pinned late on proof; 0 turns it off.
LATE_PIN_MAX_MIN="${PR_QUEUE_LATE_PIN_MAX_MIN:-10080}"
CLEAN_MERGE_MAX_HOPS="${PR_QUEUE_CLEAN_MERGE_MAX_HOPS:-8}"
MERGE_PROOF_TIMEOUT_SEC="${PR_QUEUE_MERGE_PROOF_TIMEOUT_SEC:-45}"
MERGE_PROOF_TICK_BUDGET_SEC="${PR_QUEUE_MERGE_PROOF_TICK_BUDGET_SEC:-90}"
# Extra checks (space-separated names) that must have passed on the head before
# it is armed, beyond the ones branch protection requires. Empty by default:
# review is advisory (operator decision, 2026-10-08), so the queue merges on
# ready + label + required CI. `PR_QUEUE_REQUIRED_CHECKS=review` restores the
# old gate; note a NEUTRAL `review` conclusion means "unreviewed".
# An auth-path diff needs `review` regardless (auth_path, below).
REQUIRED_CHECKS="${PR_QUEUE_REQUIRED_CHECKS-}"
# Fast preflight checks (space-separated, whitespace-free check names) that must
# conclude SUCCESS before Step 0 adds `review-requested` to a declared draft
# that does not already carry the label, preventing the shared review sweep from
# starting on an unlabelled draft whose fast lint/freshness gate is still
# pending. (Does not remove an already-present `review-requested` label across
# later pushes, and does not gate ready/queued PRs, which review_gate.py sweeps
# without `review-requested`.) Unset (default): waits on `smoke` whenever
# `smoke` appears in REQUIRED_CHECKS, FLEET_QUEUE_REQUIRED_CHECKS (JSON array),
# or the PR's check rollup. Set to "" to disable, or to explicit check names
# (e.g. "smoke validate") to override.
REVIEW_PREFLIGHT_CHECKS_SET="${PR_QUEUE_REVIEW_PREFLIGHT_CHECKS+set}"
REVIEW_PREFLIGHT_CHECKS="${PR_QUEUE_REVIEW_PREFLIGHT_CHECKS-}"
# PRs carrying any of these labels are never armed: the operator merges them
# by hand. `governance-sensitive` is what CI applies to a PR touching an
# enforcement constant. It is the one exception: while delegation is on
# (below), that label marks the PR sensitive, as a manifest match does, and
# sensitive_verdict decides whether the queue may land it.
OPERATOR_ONLY_LABELS="${PR_QUEUE_OPERATOR_ONLY_LABELS-governance-sensitive}"
SENSITIVE_LABEL="governance-sensitive"
# 1 (default): the queue may land a governance-sensitive PR under the
# conditions in the header. 0: it never arms one, as before 2026-11-16.
SENSITIVE_DELEGATED="${PR_QUEUE_SENSITIVE_DELEGATED:-1}"
# An optional veto window, in minutes counted from the current approval label.
# 0 (default, operator ruling 2026-11-29): none. 1440 was the 2026-11-16 window.
VETO_WINDOW_MIN="${PR_QUEUE_VETO_WINDOW_MIN:-0}"
# 1: a sensitive PR also needs an `Expected effect:` line in its body (the
# 2026-11-16 rule). 0 (default, operator ruling 2026-11-29): it does not.
REQUIRE_EFFECT="${PR_QUEUE_REQUIRE_EFFECT:-0}"
# Who lands a sensitive PR the queue will not arm, for its notices.
hand_lander() {
  if [ "$SENSITIVE_DELEGATED" = "0" ]; then
    echo "the operator merges it by hand"
  else
    echo "an agent lands it directly once CI is green and two model families outside its authors have reviewed the current head (operator ruling 2026-11-29)"
  fi
}
# Never delegated: the sensitivity inventory, its detector and its CI wiring.
# A diff touching one of these is hand-merge only, whatever else holds, and
# whether or not the manifest on the base still lists it.
HAND_MERGE_ONLY_PATHS="scripts/dev/governance_sensitivity_manifest.tsv scripts/dev/check_governance_sensitivity.sh .github/workflows/governance-sensitivity.yml"
# An arm on a PR carrying this label is the operator's, and the queue leaves
# it alone (it still holds the slot). Every other arm the queue did not make
# is disarmed.
OPERATOR_ARMED_LABEL="${PR_QUEUE_OPERATOR_ARMED_LABEL:-operator-armed}"
operator_only() {  # <pr-json> -> why only the operator may merge it, if so
  local l
  # A fork PR: the fleet's own PRs never come from forks, and CI cannot label
  # one (its token is read-only there), so nothing else would flag it.
  jq -e '.isCrossRepository == true' <<<"$1" >/dev/null && { echo "a fork"; return 0; }
  # A PR the operator marked to land outside the queue is never armed by it,
  # so that label only ever protects the operator's own arm (step 1).
  jq -e --arg l "$OPERATOR_ARMED_LABEL" 'any(.labels[]?; .name == $l)' <<<"$1" >/dev/null \
    && { echo "$OPERATOR_ARMED_LABEL"; return 0; }
  for l in $OPERATOR_ONLY_LABELS; do
    # Delegated: the label is judged with the diff, by sensitive_verdict.
    [ "$SENSITIVE_DELEGATED" != "0" ] && [ "$l" = "$SENSITIVE_LABEL" ] && continue
    jq -e --arg l "$l" 'any(.labels[]?; .name == $l)' <<<"$1" >/dev/null && { echo "$l"; return 0; }
  done
  return 1
}  # set it empty to require none
DRY_RUN="${PR_QUEUE_DRY_RUN:-0}"
# Which head each approval covers: "<pr> <head-sha> <labelled-at>" per line.
STATE_FILE="${PR_QUEUE_STATE_FILE:-${XDG_STATE_HOME:-$HOME/.local/state}/unitares/pr-queues/${REPO}/approvals}"
ATTENTION_FILE="${PR_QUEUE_ATTENTION_FILE:-$STATE_FILE.attention.jsonl}"
# Optional per-tick structured observations for fleet PR-attention aggregation.
# Unset by default so standalone runs keep their exact prior surface.
OBSERVATIONS_FILE="${PR_QUEUE_OBSERVATIONS_FILE:-}"
ADOPT_MIN="${PR_QUEUE_ADOPT_MIN:-720}"
OBSERVATIONS_TMP=""
OBSERVATIONS_READY=0
EVALUATED_PRS=""
TICK_SLOT_HOLDER=""
TICK_QUEUE_WALKED=0
ATTENTION_RC=0
if [ -n "$OBSERVATIONS_FILE" ] && [ "$DRY_RUN" != "1" ]; then
  mkdir -p "$(dirname "$OBSERVATIONS_FILE")" 2>/dev/null || true
  OBSERVATIONS_TMP="$OBSERVATIONS_FILE.tmp.$$"
  : >"$OBSERVATIONS_TMP" 2>/dev/null || OBSERVATIONS_TMP=""
fi

# Attention is a distinct automation outcome, not a successful tick with a log
# line somebody must happen to notice. Preserve real command failures, but turn
# an otherwise-successful tick red after recording a durable attention event.
finish() {
  local rc=$?
  trap - EXIT
  if [ -n "$OBSERVATIONS_TMP" ]; then
    if [ "$OBSERVATIONS_READY" = "1" ] && [ "$rc" -eq 0 ] && [ "$ATTENTION_RC" != "1" ]; then
      local open_json eval_json holder_json
      open_json=$(jq -c '[.[].number]' <<<"${prs:-[]}" 2>/dev/null || echo '[]')
      eval_json=$(printf '%s\n' $EVALUATED_PRS | awk 'NF && !seen[$0]++' \
        | jq -Rsc 'split("\n") | map(select(length > 0) | tonumber)' 2>/dev/null || echo '[]')
      holder_json="null"
      [ -n "$TICK_SLOT_HOLDER" ] && holder_json="$TICK_SLOT_HOLDER"
      jq -nc \
        --arg observed_at "$(date -u +%FT%TZ)" \
        --arg repo "$REPO" \
        --arg base "$BASE" \
        --argjson open_prs "$open_json" \
        --argjson evaluated_prs "$eval_json" \
        --argjson declared_deferred "${declared_deferred:-0}" \
        --argjson queue_walked "$([ "$TICK_QUEUE_WALKED" = "1" ] && echo true || echo false)" \
        --argjson slot_holder "$holder_json" \
        '{schema:"unitares.pr_queue_tick.v1",observed_at:$observed_at,repo:$repo,base:$base,
          open_prs:$open_prs,evaluated_prs:$evaluated_prs,declared_deferred:$declared_deferred,
          queue_walked:$queue_walked,slot_holder:$slot_holder}' >>"$OBSERVATIONS_TMP" 2>/dev/null \
        && mv -f "$OBSERVATIONS_TMP" "$OBSERVATIONS_FILE" 2>/dev/null \
        || rm -f "$OBSERVATIONS_TMP" 2>/dev/null
    else
      rm -f "$OBSERVATIONS_TMP" 2>/dev/null
    fi
  fi
  if [ "$rc" -eq 0 ] && [ "$ATTENTION_RC" -ne 0 ]; then rc="$ATTENTION_RC"; fi
  exit "$rc"
}
trap finish EXIT

mark_evaluated() {  # <pr>
  [ -n "$OBSERVATIONS_TMP" ] || return 0
  EVALUATED_PRS="$EVALUATED_PRS $1"
}

# Read handover markers and attribution from the same unquoted PR text.
OBSERVATION_LINES='
def plain_lines:
    [(.body // "") | splits("\\r?\\n")] as $lines
    | (reduce $lines[] as $l ({fence: "", out: []};
        ([$l | capture("^ {0,3}(?<m>`{3,}|~{3,})(?<rest>.*)$")] | first) as $run
        | if $run != null then
            if .fence == "" then
              (if ($run.m[0:1] == "`" and ($run.rest | contains("`"))) then . else .fence = $run.m end)
            elif ($run.m[0:1] == .fence[0:1] and ($run.m | length) >= (.fence | length)
                  and ($run.rest | test("^\\s*$"))) then .fence = ""
            else . end
          elif .fence != "" or ($l | test("^\\s*>")) then .
          else .out += [$l] end) | .out);
'

# Emit one machine-readable observation line per skipped/blocked PR so fleet
# consumers read the engine's exact classification instead of re-deriving it.
# Failure here must never abort a queue tick.
record_observation() {  # <pr-json> <stage> <category> <reason-key> <detail> [last-substantive-at]
  [ -n "$OBSERVATIONS_TMP" ] || return 0
  local pr_json="$1" stage="$2" category="$3" reason_key="$4" detail="$5" last_act="${6:-}"
  local adoptable="false" second_family_json="null" inactive_min="" head="" sfp=""
  [ "$last_act" = "-" ] && last_act=""
  if [ "$stage" = "queued" ] && [ "$category" = "needs_owner" ] && [ -n "$last_act" ] \
     && ! held "$pr_json" >/dev/null 2>&1 && ! operator_only "$pr_json" >/dev/null 2>&1; then
    case "$reason_key" in
      conflicting|failing|parked|required|stale-push|unpinned|changed)
        inactive_min=$(minutes_since "$last_act" 2>/dev/null) || inactive_min=""
        case "$inactive_min" in
          ''|*[!0-9]*) ;;
          *)
            if [ "$inactive_min" -ge "$ADOPT_MIN" ]; then
              adoptable="true"
              category="adoptable"
              head=$(jq -r '.headRefOid // ""' <<<"$pr_json" 2>/dev/null) || head=""
              if [ "$auth_state" = "ok" ] && [ -n "$head" ]; then
                if sfp=$(auth_path "$head" 2>/dev/null) && [ -n "$sfp" ]; then
                  case "$sfp" in
                    "its diff could not be checked"|"the review policy could not be read")
                      second_family_json='"unreadable"' ;;
                    *)
                      second_family_json=$(jq -Rn --arg s "$sfp" '$s') ;;
                  esac
                fi
              elif [ "$auth_state" = "unreadable" ]; then
                second_family_json='"unreadable"'
              fi
            fi ;;
        esac ;;
    esac
  fi
  local model="" labels_json="[]" family=""
  # -n: without it jq reads stdin, and empty stdin yields no Model line.
  model=$(jq -nr --argjson pr "$pr_json" "$OBSERVATION_LINES"'
    ($pr | plain_lines) as $plain
    | ([$plain[] | capture("^Model:[ \\t]*(?<v>[^\\r\\n]*?)[ \\t]*$"; "i") | .v] | last // "")
  ' 2>/dev/null) || model=""
  labels_json=$(jq -c '[.labels[]?.name]' <<<"$pr_json" 2>/dev/null) || labels_json="[]"
  if command -v python3 >/dev/null 2>&1; then
    family=$(python3 "$SCRIPT_DIR/queue_author_family.py" "$model" --labels-json "$labels_json" 2>/dev/null) || family=""
  fi
  if [ -z "$family" ]; then
    # python3 missing or the helper failed: keep the previous three-family rule.
    family=$(jq -nr --arg model "$model" --argjson labels "$labels_json" '
      if ($model | test("^claude"; "i")) then "anthropic"
      elif ($model | test("^(gpt|o[134](-|$)|codex)"; "i")) then "openai"
      elif ($model | test("^gemini"; "i")) then "google"
      elif any($labels[]; . == "agent/claude") then "anthropic"
      elif any($labels[]; . == "agent/gpt") then "openai"
      elif any($labels[]; . == "agent/gemini") then "google"
      else "unclassified" end
    ' 2>/dev/null) || family="unclassified"
  fi
  case "$family" in
    anthropic|openai|google|zhipu|xai|deepseek|meta|unclassified) ;;
    *) family="unclassified" ;;
  esac
  jq -nc \
    --arg observed_at "$(date -u +%FT%TZ)" \
    --arg repo "$REPO" \
    --arg base "$BASE" \
    --arg stage "$stage" \
    --arg category "$category" \
    --arg reason_key "$reason_key" \
    --arg detail "$detail" \
    --arg last_act "$last_act" \
    --arg family "$family" \
    --argjson adoptable "$adoptable" \
    --argjson second_family_path "$second_family_json" \
    --argjson pr "$pr_json" \
    "$OBSERVATION_LINES"'
    ($pr | plain_lines) as $plain
    | ([$plain[] | capture("^Model:[ \\t]*(?<v>[^\\r\\n]*?)[ \\t]*$"; "i") | .v] | last // "") as $model
    | ([$plain[] | capture("^UNITARES agent:[ \\t]*(?<v>[0-9A-Fa-f-]{36})[ \\t]*$"; "i") | .v | ascii_downcase]
       | last // "") as $uuid
    | [($pr.labels // [])[] | .name] as $labels
    | {
        schema: "unitares.pr_queue_observation.v1",
        observed_at: $observed_at,
        repo: $repo,
        base: $base,
        pr_number: $pr.number,
        title: (($pr.title // "")[0:120]),
        head_ref: ($pr.headRefName // ""),
        head_sha: ($pr.headRefOid // ""),
        is_draft: ($pr.isDraft // false),
        labels: $labels,
        stage: $stage,
        category: $category,
        reason_key: $reason_key,
        detail: $detail,
        author_agent_uuid: $uuid,
        author_model: $model,
        author_family: $family,
        second_family_path: $second_family_path,
        last_substantive_activity_at: (if $last_act == "" then null else $last_act end),
        adoptable_candidate: $adoptable
      }
    ' >>"$OBSERVATIONS_TMP" 2>/dev/null || true
}

log() { echo "$(date -u +%FT%TZ) $*"; }

# Mutating gh calls go through here so a dry run prints them instead.
act() {
  if [ "$DRY_RUN" = "1" ]; then
    log "dry-run: $*"
  else
    "$@"
  fi
}

# One PR comment per lasting skip reason and head, so the reason is visible on
# the PR and not only in this machine's log: whoever looks next (its owner, or
# an agent adopting it) sees what to do. A hidden marker dedupes; a new push
# (a new head) gets a fresh notice. PR_QUEUE_NOTIFY=0 turns it off.
NOTIFY="${PR_QUEUE_NOTIFY:-1}"
notify() {  # <pr> <reason-key> <head-sha> <message> [additional-reason]
  [ "$NOTIFY" = "1" ] || return 0
  local marker="" reason tag bodies
  bodies=$(gh api --paginate "repos/$REPO/issues/$1/comments" --jq '.[].body' 2>/dev/null) || return 0
  # The queue can move on before a missing check can be diagnosed. Record
  # both reasons in one comment when possible, or just the new one later.
  for reason in "$2" "${5:-}"; do
    [ -n "$reason" ] || continue
    tag="<!-- pr-queue-notice $reason ${3:0:12} -->"
    grep -qF -- "$tag" <<<"$bodies" && continue
    marker="${marker:+$marker }$tag"
  done
  [ -n "$marker" ] || return 0
  act gh pr comment "$1" -R "$REPO" --body "$marker
**Merge queue:** $4" >/dev/null || log "#$1 notice could not be posted"
}

record_attention() {  # <pr> <head> <merge-state> <held-minutes> <next-action>
  local key="opaque-blocked:$1:$2" dir tmp
  [ "$DRY_RUN" = "1" ] && return 0
  if [ -f "$ATTENTION_FILE" ] \
     && jq -e --arg key "$key" 'select(.key == $key)' "$ATTENTION_FILE" >/dev/null 2>&1; then
    return 0
  fi
  dir=$(dirname "$ATTENTION_FILE")
  mkdir -p "$dir" || return 1
  tmp="$ATTENTION_FILE.tmp.$$"
  { [ ! -f "$ATTENTION_FILE" ] || cat "$ATTENTION_FILE"; \
    jq -nc --arg key "$key" --arg observed_at "$(date -u +%FT%TZ)" \
      --arg repo "$REPO" --arg base "$BASE" --argjson pr "$1" \
      --arg head "$2" --arg merge_state "$3" --argjson held_minutes "$4" \
      --arg next_action "$5" \
      '{schema:"unitares.pr_queue_attention.v1",key:$key,observed_at:$observed_at,
        repo:$repo,base:$base,pr_number:$pr,head_sha:$head,
        queue_phase:"blocked",blocker:"opaque_merge_block",
        merge_state:$merge_state,held_minutes:$held_minutes,
        owner_role:"dependency-steward",next_action:$next_action,
        terminal_state:null}'; } >"$tmp" || { rm -f "$tmp"; return 1; }
  mv "$tmp" "$ATTENTION_FILE"
}

has_opaque_attention() {  # <pr> <head>
  local key="opaque-blocked:$1:$2"
  [ -f "$ATTENTION_FILE" ] \
    && jq -e --arg key "$key" 'select(.key == $key)' "$ATTENTION_FILE" >/dev/null 2>&1
}

opaque_blocked() {  # <pr-json>
  [ "$(jq -r .mergeStateStatus <<<"$1")" = "BLOCKED" ] \
    && [ "$(q 'failed | length' <<<"$1")" -eq 0 ] \
    && [ "$(q 'pending | length' <<<"$1")" -eq 0 ] \
    && [ "$(q 'parked | length' <<<"$1")" -eq 0 ]
}

minutes_since() { jq -rn --arg d "$1" '((now - ($d | fromdateiso8601)) / 60) | floor'; }

command -v jq >/dev/null || { log "jq not found; nothing done"; exit 1; }
# Step 0's time budget (see there). Checked before anything is read or written.
DECLARED_DEADLINE_SEC="${PR_QUEUE_DECLARED_DEADLINE_SEC:-120}"
case "$DECLARED_DEADLINE_SEC" in
  ''|*[!0-9]*) log "PR_QUEUE_DECLARED_DEADLINE_SEC must be a whole number of seconds; nothing done"; exit 1 ;;
esac
case "$LATE_PIN_MAX_MIN" in
  ''|0?*|*[!0-9]*) log "PR_QUEUE_LATE_PIN_MAX_MIN must be a whole number of minutes (0 turns late pinning off); nothing done"; exit 1 ;;
esac
case "$CLEAN_MERGE_MAX_HOPS" in
  ''|0|0?*|*[!0-9]*) log "PR_QUEUE_CLEAN_MERGE_MAX_HOPS must be a positive whole number; nothing done"; exit 1 ;;
esac
case "$MERGE_PROOF_TIMEOUT_SEC" in
  ''|0|0?*|*[!0-9]*) log "PR_QUEUE_MERGE_PROOF_TIMEOUT_SEC must be a positive whole number of seconds; nothing done"; exit 1 ;;
esac
case "$MERGE_PROOF_TICK_BUDGET_SEC" in
  ''|0|0?*|*[!0-9]*) log "PR_QUEUE_MERGE_PROOF_TICK_BUDGET_SEC must be a positive whole number of seconds; nothing done"; exit 1 ;;
esac
[ "$MERGE_PROOF_TIMEOUT_SEC" -gt "$MERGE_PROOF_TICK_BUDGET_SEC" ] && MERGE_PROOF_TIMEOUT_SEC="$MERGE_PROOF_TICK_BUDGET_SEC"
# At most six digits (about 694 days), so the shell's integer comparison
# below can never overflow into an error that reads as "no window", and no
# leading zero, which jq --argjson rejects when it computes the window's end.
case "$VETO_WINDOW_MIN" in
  *[!0-9]*|???????*|0?*) log "PR_QUEUE_VETO_WINDOW_MIN must be a whole number of minutes (at most 999999, no leading zero); nothing done"; exit 1 ;;
esac
case "$REQUIRE_EFFECT" in
  0|1) ;;
  *) log "PR_QUEUE_REQUIRE_EFFECT must be 0 or 1; nothing done"; exit 1 ;;
esac
case "$ADOPT_MIN" in
  ''|*[!0-9]*) log "PR_QUEUE_ADOPT_MIN must be a whole number of minutes; nothing done"; exit 1 ;;
esac
case "$INFRA_RETRY_MAX" in
  ''|0?*|*[!0-9]*) log "PR_QUEUE_INFRA_RETRY_MAX must be a whole number (no leading zero); nothing done"; exit 1 ;;
esac
case "$INFRA_RETRY_BACKOFF_MIN" in
  ''|0?*|*[!0-9]*) log "PR_QUEUE_INFRA_RETRY_BACKOFF_MIN must be a whole number of minutes (no leading zero); nothing done"; exit 1 ;;
esac

READ_RETRY_DELAY="${PR_QUEUE_READ_RETRY_DELAY:-1}"
gh_read_once_retry() {
  local out
  if out=$("$@" 2>/dev/null); then
    [ -z "$out" ] || printf '%s\n' "$out"
    return 0
  fi
  [ "$READ_RETRY_DELAY" != "0" ] && sleep "$READ_RETRY_DELAY"
  out=$("$@" 2>/dev/null) || return 1
  [ -z "$out" ] || printf '%s\n' "$out"
}

REQUIRED_WAIT_TICKS="${PR_QUEUE_REQUIRED_WAIT_TICKS:-6}"
case "$REQUIRED_WAIT_TICKS" in
  ''|0|0?*|*[!0-9]*) log "PR_QUEUE_REQUIRED_WAIT_TICKS must be a positive whole number; nothing done"; exit 1 ;;
esac
UNREADABLE_TICKS="${PR_QUEUE_UNREADABLE_TICKS:-3}"
UNREADABLE_FILE="$STATE_FILE.unreadable"
record_unreadable() {  # <slot> <head>
  [ "$DRY_RUN" = "1" ] && return 0
  mkdir -p "$(dirname "$UNREADABLE_FILE")" 2>/dev/null && echo "$1 $2" >>"$UNREADABLE_FILE" 2>/dev/null
}
unreadable_ticks() {  # <slot> <head> -> count (0 when the record cannot be read)
  local c
  [ -f "$UNREADABLE_FILE" ] || { echo 0; return 0; }
  c=$(awk -v s="$1" -v h="$2" '$1 == s && $2 == h { c++ } END { print c + 0 }' "$UNREADABLE_FILE" 2>/dev/null) || c=""
  case "$c" in ''|*[!0-9]*) echo 0 ;; *) echo "$c" ;; esac
}
clear_unreadable() {  # <slot>
  [ "$DRY_RUN" = "1" ] && return 0
  [ -f "$UNREADABLE_FILE" ] || return 0
  awk -v s="$1" '$1 != s' "$UNREADABLE_FILE" >"$UNREADABLE_FILE.tmp" 2>/dev/null && mv "$UNREADABLE_FILE.tmp" "$UNREADABLE_FILE" 2>/dev/null || true
}

# Spaced exponential backoff retries for positively-classified unassigned-runner
# starvation: "<pr> <lineage-ts> <attempts> <next-retry-epoch>" per PR. Keyed to
# the approval/declaration lineage (not per head) so base updates cannot reset
# the budget, and kept separate from code-failure `merge-retried`.
INFRA_RETRIES_FILE="$STATE_FILE.infra-retries"
infra_retry_state() {  # <pr> <lineage-ts> -> "<attempts> <next-epoch>"; fails closed on unreadable/corrupt file
  local row
  if [ -e "$INFRA_RETRIES_FILE" ]; then
    [ -f "$INFRA_RETRIES_FILE" ] && [ -r "$INFRA_RETRIES_FILE" ] || return 1
  else
    echo "0 0"
    return 0
  fi
  row=$(awk -v n="$1" -v l="$2" '
    $1 == n && $2 == l {
      found = 1
      if (NF >= 4 && $3 ~ /^(0|[1-9][0-9]*)$/ && $4 ~ /^(0|[1-9][0-9]*)$/) {
        val = $3 " " $4
      } else {
        val = "BAD"
      }
    }
    END { if (found) print val; else print "0 0" }
  ' "$INFRA_RETRIES_FILE" 2>/dev/null) || return 1
  [ "$row" != "BAD" ] && [ -n "$row" ] || return 1
  echo "$row"
}
infra_backoff_seconds() {  # <attempt-number (1-based)> -> exponential backoff seconds (capped at 2^6x)
  local exp=$(( $1 - 1 ))
  [ "$exp" -lt 0 ] && exp=0
  [ "$exp" -gt 6 ] && exp=6
  echo $(( INFRA_RETRY_BACKOFF_MIN * 60 * (1 << exp) ))
}
record_infra_retry() {  # <pr> <lineage-ts> <attempts> <next-epoch>
  local tmp
  [ "$DRY_RUN" = "1" ] && return 0
  mkdir -p "$(dirname "$INFRA_RETRIES_FILE")" || return 1
  tmp="$INFRA_RETRIES_FILE.tmp.$$"
  if [ -f "$INFRA_RETRIES_FILE" ]; then
    [ -r "$INFRA_RETRIES_FILE" ] || return 1
    awk -v n="$1" '$1 != n' "$INFRA_RETRIES_FILE" >"$tmp" || { rm -f "$tmp"; return 1; }
  else
    : >"$tmp" || { rm -f "$tmp"; return 1; }
  fi
  echo "$1 $2 $3 $4" >>"$tmp" && mv "$tmp" "$INFRA_RETRIES_FILE" || { rm -f "$tmp"; return 1; }
}
clear_infra_retries() {  # <pr>
  local tmp
  [ "$DRY_RUN" = "1" ] && return 0
  [ -f "$INFRA_RETRIES_FILE" ] || return 0
  [ -r "$INFRA_RETRIES_FILE" ] || return 1
  tmp="$INFRA_RETRIES_FILE.tmp.$$"
  awk -v n="$1" '$1 != n' "$INFRA_RETRIES_FILE" >"$tmp" && mv "$tmp" "$INFRA_RETRIES_FILE" || { rm -f "$tmp"; return 1; }
}
# Prints the single Actions run ID when every failed check is strictly a subset
# of {`macos platform tests`, `test (3.12)`}, `macos platform tests` concluded
# CANCELLED, and every failed entry resolves to the same Actions run ID; returns
# 1 otherwise with zero API calls.
macos_runner_candidate_run() {  # <pr-json>
  local run_id
  run_id=$(q -r '
    failed as $f
    | if ($f | length) == 0 then empty
      elif all($f[]; ((.name // .context // "") == "macos platform tests" or (.name // .context // "") == "test (3.12)"))
           and any($f[]; (.name // .context // "") == "macos platform tests" and (.conclusion // "") == "CANCELLED")
      then
        [$f[] | (.detailsUrl // .targetUrl // "") | try (capture("/actions/runs/(?<id>[0-9]+)").id) catch null] as $ids
        | if all($ids[]; . != null) and (($ids | unique | length) == 1) then $ids[0] else empty end
      else empty end' <<<"$1" 2>/dev/null) || return 1
  [ -n "$run_id" ] || return 1
  echo "$run_id"
}
# Exit codes: 0=unassigned-runner (prints failure epoch on stdout),
# 2=retry in flight/CI grace, 3=transient API/tool error (defer), 1=not starvation
classify_infra_failure() {  # <run-id> <head-sha>
  local classifier="$SCRIPT_DIR/classify_infra_failure.py"
  [ -f "$classifier" ] || return 1
  command -v python3 >/dev/null 2>&1 || return 1
  python3 "$classifier" --repo "$REPO" --run-id "$1" --head "$2"
}

# Pin the base before reading the PRs, so the rules, the diffs and the PRs'
# merge states all describe the same base commit; arming re-checks it.
tick_base_sha=$(gh_read_once_retry gh api "repos/$REPO/commits/$BASE" --jq .sha) || tick_base_sha=""

# gh pr list defaults to 30 results; the queue must see every open PR.
prs=$(gh pr list -R "$REPO" --state open --limit 500 \
  --json number,title,isDraft,mergeable,mergeStateStatus,autoMergeRequest,baseRefName,headRefName,labels,statusCheckRollup,body,headRefOid,isCrossRepository,author,updatedAt) \
  || { log "gh pr list failed; nothing done"; exit 1; }
OBSERVATIONS_READY=1

# gh pr list caps statusCheckRollup at 100 entries per PR (no GraphQL pagination
# on nested contexts); gh pr view paginates. Re-read any capped rollup before
# evaluating checks (#3016).
for n in $(jq -r '.[] | select((.statusCheckRollup | length) >= 100) | .number' <<<"$prs"); do
  full_rollup=$(gh pr view "$n" -R "$REPO" --json statusCheckRollup 2>/dev/null) \
    && prs=$(jq --argjson n "$n" --argjson r "$full_rollup" \
      'map(if .number == $n then .statusCheckRollup = $r.statusCheckRollup else . end)' <<<"$prs") \
    || { log "#$n statusCheckRollup hit 100-entry cap and gh pr view failed; nothing done"; exit 1; }
done

# Shared jq vocabulary. A check has FAILED when a finished run concluded badly
# (CheckRun) or a status context reports failure (StatusContext); it is PENDING
# while queued or running; ACTION_REQUIRED needs someone to address the check.
# Its details say whether that means a review finding, missing review coverage,
# or approval for a workflow run. A head whose CI was re-run or retriggered carries
# earlier entries alongside the current run in statusCheckRollup; `rollup`
# keeps only the newest non-SKIPPED entry per check name (#3016).
JQ_DEFS='
def labelled($l): any(.labels[]?; .name == $l);
def rollup: [(.statusCheckRollup // [])
  | group_by(.name // .context)[]
  | ((map(select((.conclusion // "") != "SKIPPED")) | if length > 0 then . else null end) // .)
  | (map([(.startedAt // .completedAt // ""), (.completedAt // "")]) | max) as $newest
  | .[] | select([(.startedAt // .completedAt // ""), (.completedAt // "")] == $newest)];
def failed: [rollup[]
  | select(((.conclusion // "") | test("^(FAILURE|TIMED_OUT|CANCELLED|STARTUP_FAILURE)$"))
           or ((.state // "") | test("^(FAILURE|ERROR)$")))];
def pending: [rollup[]
  | select(((.status // "") | test("^(QUEUED|IN_PROGRESS|PENDING|WAITING|REQUESTED)$"))
           or ((.state // "") | test("^(PENDING|EXPECTED)$")))];
def parked: [rollup[] | select((.conclusion // "") == "ACTION_REQUIRED")];
def parked_check_names: parked | map(.name // .context // "unnamed check") | unique | join(", ");
'
# q [jq options...] EXPR — jq with the vocabulary above; the filter comes last.
q() { local expr="${!#}"; jq "${@:1:$#-1}" "$JQ_DEFS $expr"; }

# Checks that have finished failing on the base commit itself, one name per
# line. A PR whose failures all appear here is waiting on the base, not on its
# owner: it spends no retry and is not reported stuck (a fixture date that
# expired on 2027-01-01 turned master red and parked every PR the queue
# updated onto it). A commit carries several runs of a name (check suites,
# re-runs), so every run is read and the newest finished, non-skipped run of
# each name decides: a re-run still going leaves the last finished answer
# standing. Unreadable means empty, the old behaviour.
base_failed_names=""
base_pending_names=""
if [ -n "$tick_base_sha" ]; then
  if base_runs=$(gh api --paginate "repos/$REPO/commits/$tick_base_sha/check-runs?filter=all&per_page=100" 2>/dev/null) \
     && base_failed_names=$(jq -rs '
          [.[].check_runs[]?]
          | map(select(.status == "completed" and (.conclusion // "") != "skipped"))
          | group_by(.name)[]
          | max_by([(.started_at // .completed_at // ""), (.completed_at // "")])
          | select((.conclusion // "") | test("^(failure|timed_out|startup_failure)$"))
          | .name' <<<"$base_runs" | sort -u) \
     && base_pending_names=$(jq -rs '
          [.[].check_runs[]?]
          | group_by(.name)[]
          | select((map(select(.status == "completed" and (.conclusion // "") != "skipped" and (.conclusion // "") != "cancelled")) | length) == 0)
          | select(any(.[]; ((.status // "completed") | test("^(queued|in_progress|pending|waiting|requested)$"))))
          | .[0].name' <<<"$base_runs" | sort -u); then
    [ -z "$base_failed_names" ] \
      || log "$BASE at ${tick_base_sha:0:8} is failing $(paste -sd '|' - <<<"$base_failed_names" | sed 's/|/, /g'); PRs failing only those wait for $BASE"
    [ -z "$base_pending_names" ] \
      || log "$BASE at ${tick_base_sha:0:8} has pending checks $(paste -sd '|' - <<<"$base_pending_names" | sed 's/|/, /g'); PRs failing only base-red/pending checks wait for $BASE"
  else
    base_failed_names=""
    base_pending_names=""
    log "checks on $BASE at ${tick_base_sha:0:8} could not be read; failures are not compared with the base this tick"
  fi
fi

# Commit statuses failing or pending on the base, one context per line. Read at
# most once a tick, and only when a PR fails a status context: the combined
# status lists the latest state of each context. Unreadable means empty.
base_failed_contexts=""
base_pending_contexts=""
base_contexts_read=0
read_base_failed_contexts() {
  local raw
  [ "$base_contexts_read" = "1" ] && return 0
  base_contexts_read=1
  [ -n "$tick_base_sha" ] || return 0
  raw=$(gh api --paginate "repos/$REPO/commits/$tick_base_sha/status?per_page=100" 2>/dev/null) || return 0
  base_failed_contexts=$(jq -rs '[.[].statuses[]?] | map(select(.state == "failure" or .state == "error")) | .[].context' <<<"$raw" 2>/dev/null | sort -u) || base_failed_contexts=""
  base_pending_contexts=$(jq -rs '[.[].statuses[]?] | map(select(.state == "pending" or .state == "expected")) | .[].context' <<<"$raw" 2>/dev/null | sort -u) || base_pending_contexts=""
}

# <pr-json> [jq prefix] -> succeeds when the PR has failing checks and every
# one of them is also failing on the base: check runs against the base's check
# runs, status contexts against its commit statuses.
base_explains_failures() {
  local runs contexts name
  runs=$(q -r "${2:-.} | failed | map(select(.name != null) | .name) | unique | .[]" <<<"$1") || return 1
  contexts=$(q -r "${2:-.} | failed | map(select(.name == null) | (.context // \"\")) | unique | .[]" <<<"$1") || return 1
  [ -n "$runs$contexts" ] || return 1
  if [ -n "$runs" ]; then
    [ -n "$base_failed_names" ] || return 1
    while IFS= read -r name; do
      [ -n "$name" ] && grep -qxF -- "$name" <<<"$base_failed_names" || return 1
    done <<<"$runs"
  fi
  if [ -n "$contexts" ]; then
    read_base_failed_contexts
    [ -n "$base_failed_contexts" ] || return 1
    while IFS= read -r name; do
      [ -n "$name" ] && grep -qxF -- "$name" <<<"$base_failed_contexts" || return 1
    done <<<"$contexts"
  fi
}

# <pr-json> [jq prefix] -> succeeds when the PR has failing checks, every one
# of them is either failing or still pending on the base commit, and at least
# one is pending (so base CI has not yet produced a verdict for it, e.g. right
# after a base-fix PR merges onto a queued runner).
base_pending_explains_failures() {
  local runs contexts name saw_pending=0
  runs=$(q -r "${2:-.} | failed | map(select(.name != null) | .name) | unique | .[]" <<<"$1") || return 1
  contexts=$(q -r "${2:-.} | failed | map(select(.name == null) | (.context // \"\")) | unique | .[]" <<<"$1") || return 1
  [ -n "$runs$contexts" ] || return 1
  if [ -n "$runs" ]; then
    while IFS= read -r name; do
      [ -n "$name" ] || return 1
      if [ -n "$base_pending_names" ] && grep -qxF -- "$name" <<<"$base_pending_names"; then
        saw_pending=1
      elif [ -n "$base_failed_names" ] && grep -qxF -- "$name" <<<"$base_failed_names"; then
        :
      else
        return 1
      fi
    done <<<"$runs"
  fi
  if [ -n "$contexts" ]; then
    read_base_failed_contexts
    while IFS= read -r name; do
      [ -n "$name" ] || return 1
      if [ -n "$base_pending_contexts" ] && grep -qxF -- "$name" <<<"$base_pending_contexts"; then
        saw_pending=1
      elif [ -n "$base_failed_contexts" ] && grep -qxF -- "$name" <<<"$base_failed_contexts"; then
        :
      else
        return 1
      fi
    done <<<"$contexts"
  fi
  [ "$saw_pending" -eq 1 ]
}

# Repositories without strict branch protection report UNSTABLE (not BEHIND)
# when a failing PR head does not contain the current base commit.
head_behind_base() {  # <head-sha> -> 0 when compare proves head lacks tick_base_sha
  [ -n "$tick_base_sha" ] || return 1
  local cmp
  cmp=$(gh_read_once_retry gh api "repos/$REPO/compare/${tick_base_sha}...$1") || return 1
  jq -e --arg b "$tick_base_sha" '
    ((.behind_by // 0) | tonumber? // 0) > 0
    or ((.merge_base_commit.sha // "") != "" and .merge_base_commit.sha != $b)
  ' <<<"$cmp" >/dev/null 2>&1
}
base_failure_names() {  # <pr-json> [jq prefix] -> its failing check names, comma-joined
  q -r "${2:-.} | failed | map(.name // .context) | unique | join(\", \")" <<<"$1"
}
# A retry is handed back at most once per approval: a base that keeps
# flaking red on a check the PR really fails would otherwise hand it back and
# update the PR on every red-green swing, the churn #3468 stopped.
BASE_RED_HANDBACKS_FILE="$STATE_FILE.base-red-handbacks"
base_red_handed_back() {  # <pr> <approval-time> -> succeeds when already handed back, or when the record cannot be read
  [ -e "$BASE_RED_HANDBACKS_FILE" ] || return 1
  [ -r "$BASE_RED_HANDBACKS_FILE" ] || return 0
  awk -v n="$1" -v t="$2" '$1 == n && $2 == t { f = 1 } END { exit !f }' "$BASE_RED_HANDBACKS_FILE"
}
forget_base_red_handback() {  # <pr>
  local tmp
  [ "$DRY_RUN" = "1" ] && return 0
  [ -f "$BASE_RED_HANDBACKS_FILE" ] || return 0
  tmp="$BASE_RED_HANDBACKS_FILE.tmp.$$"
  if awk -v n="$1" '$1 != n' "$BASE_RED_HANDBACKS_FILE" >"$tmp"; then
    mv "$tmp" "$BASE_RED_HANDBACKS_FILE"
  else
    rm -f "$tmp"; return 1
  fi
}
record_base_red_handback() {  # <pr> <approval-time>
  local tmp
  [ "$DRY_RUN" = "1" ] && return 0
  mkdir -p "$(dirname "$BASE_RED_HANDBACKS_FILE")" || return 1
  tmp="$BASE_RED_HANDBACKS_FILE.tmp.$$"
  if ( if [ -e "$BASE_RED_HANDBACKS_FILE" ]; then awk -v n="$1" '$1 != n' "$BASE_RED_HANDBACKS_FILE" || exit 1; fi
       echo "$1 $2" ) >"$tmp"; then
    mv "$tmp" "$BASE_RED_HANDBACKS_FILE"
  else
    rm -f "$tmp"; return 1
  fi
}

# <head-sha> -> {"check_runs": [every `review` run on that head]}; fails when
# they cannot be read. `filter=all`, because GitHub's default returns only the
# latest run of each name, which on a head shared by two PRs is one PR's.
review_check_runs() {
  local pages
  pages=$(gh api --paginate "repos/$REPO/commits/$1/check-runs?check_name=review&filter=all&per_page=100" 2>/dev/null) \
    || return 1
  jq -cs 'if length > 0 and all(.[]; (.check_runs | type) == "array")
          then {check_runs: [.[].check_runs[] | select(.name == "review")]} else error("unreadable") end' \
    <<<"$pages" 2>/dev/null
}

# A check run belongs to a commit, so on a head shared by two PRs each PR's
# statusCheckRollup carries both PRs' `review` runs, and the newest decides
# for both: the other PR's pass, findings or pending run would stand in for
# this one's. The gate tags each run `unitares-review:<pr>:<head>`
# (review_gate.py post_check). For every PR the queue may act on, the rollup's
# `review` entries are replaced here with that PR's own runs, so every later
# check (required, failed, pending, parked) reads this PR's review. Once a
# head has a tagged run, an untagged one there cannot be attributed to any PR
# and is dropped, so it never lends one PR's pass to another; a head with no
# tagged run at all (runs from before the tag, #2352) is left
# as GitHub reported it. When the runs cannot be read this tick (logged), the
# rollup's `review` entries, which may be any PR's, collapse to one: the most
# blocking of them (failing, then parked), else pending. `rollup` alone would
# keep only the newest, which can be another PR's pass over this PR's
# findings. Findings are never hidden, and a pass is never borrowed. Skipped
# runs (a workflow that also fires on `labeled` adds one) never count, so a
# head carrying only other PRs' runs has no `review` for this PR: MISSING,
# which the queue waits on.
review_runs_unreadable=" "
# "<pr> <started_at>" per PR: when GitHub first stamped this PR's own tagged
# `review` run on its current head. Kept for late_pin_proof, at no extra read.
review_first_seen=""
for n in $(q -r --arg r "$READY_LABEL" '.[] | select((.isDraft | not) or labelled($r))
             | select(any(.statusCheckRollup[]?; (.name // .context) == "review")) | .number' <<<"$prs"); do
  head=$(jq -r --argjson n "$n" '.[] | select(.number == $n) | .headRefOid' <<<"$prs")
  if ! runs=$(review_check_runs "$head"); then
    review_runs_unreadable="$review_runs_unreadable$n "
    log "#$n review runs on ${head:0:8} could not be read; its review reads as the most blocking entry there, else pending"
    prs=$(jq --argjson n "$n" '
      def bad: ((.conclusion // "") | test("^(FAILURE|TIMED_OUT|CANCELLED|STARTUP_FAILURE)$"))
               or ((.state // "") | test("^(FAILURE|ERROR)$"));
      map(if .number == $n then
            ([.statusCheckRollup[] | select((.name // .context) == "review")]) as $r
            | .statusCheckRollup = ([.statusCheckRollup[] | select((.name // .context) != "review")]
                + [([$r[] | select(bad)] + [$r[] | select((.conclusion // "") == "ACTION_REQUIRED")]
                    + [{__typename: "CheckRun", name: "review", status: "PENDING", conclusion: null}])[0]
                   | del(.startedAt, .completedAt)])
          else . end)' <<<"$prs") || { log "#$n review runs could not be applied; nothing done"; exit 1; }
    continue
  fi
  mine=$(jq -c --arg id "unitares-review:$n:$head" '
      if any(.check_runs[]; (.external_id // "") != "") | not then null
      else [.check_runs[] | select(.external_id == $id)
            | select((.conclusion // "") != "skipped")
            | {__typename: "CheckRun", name,
               status: ((.status // "completed") | ascii_upcase),
               conclusion: ((.conclusion // "") | ascii_upcase | if . == "" then null else . end),
               startedAt: .started_at, completedAt: .completed_at, detailsUrl: .details_url}]
      end' <<<"$runs") \
    || { log "#$n review runs on ${head:0:8} could not be parsed; its rollup is read as reported"; continue; }
  [ "$mine" = "null" ] && continue
  seen=$(jq -r --arg id "unitares-review:$n:$head" --arg head "$head" '
    [.check_runs[]
     | select(.external_id == $id and .head_sha == $head and .app.slug? == "github-actions")
     | (.started_at // "") | strings
     | select(test("^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:]{8}Z$"))] | min // empty' <<<"$runs" 2>/dev/null) || seen=""
  [ -z "$seen" ] || review_first_seen+="$n $seen"$'\n'
  prs=$(jq --argjson n "$n" --argjson m "$mine" \
    'map(if .number == $n then .statusCheckRollup = ([.statusCheckRollup[] | select((.name // .context) != "review")] + $m) else . end)' \
    <<<"$prs") || { log "#$n review runs could not be applied; nothing done"; exit 1; }
done

# GitHub labels remain on a merged PR, but they are not part of the landed Git
# object. Preserve the exact model identifier from the PR's final `Model:` line
# in the squash subject, where it survives branch deletion and is visible to
# `git log`. This is the same self-reported value as the PR family label, not
# verified model provenance. Unknown, unavailable, whitespace-containing or
# otherwise non-identifier values keep GitHub's default subject.
squash_subject() {  # <pr-json> -> custom subject, or empty for GitHub's default
  jq -r '
    ([((.body // "") | splits("\\r?\\n"))
      | capture("^Model:[ \\t]*(?<model>[^\\r\\n]*?)[ \\t]*$"; "i")
      | .model] | last // "") as $model
    | if (($model | ascii_downcase) != "unavailable"
          and ($model | test("^[A-Za-z0-9][A-Za-z0-9._/+:-]{0,127}$")))
      then "\(.title) [model:\($model)] (#\(.number))"
      else ""
      end
  ' <<<"$1"
}

# The subject holds only the model. The squash body ends with the PR's final
# `Model:` and `UNITARES agent:` lines as trailers, so the landed commit names
# both together whatever its branch commits said. Same self-reported values;
# an unusable Model line is left out. A fix PR's detection record (who noticed
# the defect: scripts/dev/check_detection_record.py) goes just above them, each
# field's last line in a fixed order, so the landed commit keeps it too. Empty
# for a PR with neither, which keeps GitHub's default body.
squash_signature() {  # <pr-json> -> trailer lines, or empty
  jq -r '
    [(.body // "") | splits("\\r?\\n")] as $lines
    # Detection lines count only outside fenced code and block quotes, by the
    # same rules as scripts/dev/check_detection_record.py, so a quoted example
    # cannot replace the record the check accepted.
    | (reduce $lines[] as $l ({fence: "", out: []};
        ([$l | capture("^ {0,3}(?<m>`{3,}|~{3,})(?<rest>.*)$")] | first) as $run
        | if $run != null then
            if .fence == "" then
              (if ($run.m[0:1] == "`" and ($run.rest | contains("`"))) then . else .fence = $run.m end)
            elif ($run.m[0:1] == .fence[0:1] and ($run.m | length) >= (.fence | length)
                  and ($run.rest | test("^\\s*$"))) then .fence = ""
            else . end
          elif .fence != "" or ($l | test("^\\s*>")) then .
          else .out += [$l] end) | .out) as $plain
    | [ "Defect-in", "Detected-by", "Detection-trigger", "Prompted-by", "Detected-at", "Detection-record" ]
      as $fields
    | [ $fields[] as $f
        | ([$plain[] | capture("^\($f):[ \\t]*(?<v>[^\\r\\n]*?)[ \\t]*$"; "i") | .v
            | select(test("^[^`<>]{1,200}$"))] | last) as $v
        | select($v != null) | "\($f): \($v)" ] as $detection
    | ([$lines[] | capture("^Model:[ \\t]*(?<v>[^\\r\\n]*?)[ \\t]*$"; "i") | .v] | last // "") as $model
    | ([$lines[] | capture("^UNITARES agent:[ \\t]*(?<v>[0-9A-Fa-f-]{36})[ \\t]*$"; "i") | .v]
       | last // "") as $agent
    | $detection + [ (if ($model | ascii_downcase) == "unavailable" then "Model: unavailable"
         elif ($model | test("^[A-Za-z0-9][A-Za-z0-9._/+:-]{0,127}$")) then "Model: \($model)"
         else empty end),
        (if $agent != "" then "UNITARES agent: \($agent)" else empty end) ]
    | join("\n")
  ' <<<"$1"
}

# GitHub's default squash body lists the branch commits and then credits their
# authors; a custom body replaces all of it, so rebuild that with the
# signature as its own paragraph just above the credits. `UNITARES agent` is
# not a valid Git trailer key (it has a space), and inside the final paragraph
# it would stop Git, and GitHub's co-author credit, reading that block.
squash_body() {  # <commits-json> <signature> -> squash commit body
  jq -r --arg sig "$2" '
    ([.[] | .commit.author | select(.email != "noreply@github.com")
          | "Co-authored-by: \(.name) <\(.email)>"]
     + [.[] | .commit.message | splits("\\r?\\n") | select(test("^Co-authored-by:"; "i"))]
     | reduce .[] as $c ([]; if any(.[]; . == $c) then . else . + [$c] end)) as $co
    | ([.[] | select((.parents // []) | length < 2)  # GitHub lists no merge commits
          | "* " + (.commit.message | sub("\\s+$"; ""))] | join("\n\n")) as $list
    | [(if $list == "" then empty else $list, "---------" end),
       (if $sig == "" then empty else $sig end),
       (if ($co | length) == 0 then empty else ($co | join("\n")) end)]
    | join("\n\n")
  ' <<<"$1"
}

subject_key() {  # <subject> [signature] -> whitespace-free value for the arm journal
  # Unsigned keys keep their old form, so upgrading re-arms only signed PRs.
  jq -rn --arg subject "$1" --arg sig "${2:-}" '
    if $sig != "" then "b64:" + (($subject + "\n" + $sig) | @base64)
    elif $subject == "" then "default" else "b64:" + ($subject | @base64) end
  '
}

# --- approval helpers -----------------------------------------------------------
# When did the approval label last go on, when was the last commit that was not
# a base-update merge (GitHub's updater, `gh pr update-branch`), and when was
# the last substantive activity (excluding babysitter notices and automated
# retry/review-request label chatter)?
# Prints tagged lines: `L <ts>`, `C <ts>`, and `A <ts>`, plus `M <ts>` for any
# event that can change what a label covers and `R <ts> <new head>` for one
# that can take the head backwards (both read only by late_pin_proof).
approval_times() {
  # --paginate without --jq prints one JSON array per page; jq reads the stream.
  gh api --paginate "repos/$REPO/issues/$1/timeline" 2>/dev/null | jq -r \
    --arg l "$LABEL" --arg r "$RETRIED_LABEL" --arg q "$REVIEW_REQUEST_LABEL" '
    .[] | (
      (if .event == "committed" then "M \(.committer.date // "unknown")"
       elif ((.event // "") | tostring | test("^(head_ref_(force_pushed|deleted|restored)|base_ref_changed|base_ref_force_pushed|automatic_base_change_(succeeded|failed)|convert_to_draft|closed|reopened)$"))
       then "M \(.created_at // "unknown")",
         (if (.event | startswith("head_ref_"))
          then "R \(.created_at // "unknown") \(if .event == "head_ref_force_pushed" then (.commit_id // "unknown") else "unknown" end)"
          else empty end)
       else empty end),
      if .event == "labeled" and .label.name == $l and (.created_at // "") != "" then
        "L \(.created_at)", "A \(.created_at)"
      elif .event == "committed"
           and ((.committer.name == "GitHub" and (.message | startswith("Merge branch ")))
                | not)
           and (.committer.date // "") != "" then
        "C \(.committer.date)", "A \(.committer.date)"
      elif .event == "commented" and ((.updated_at // .created_at // "") != "")
           and ((.body // "") | contains("<!-- pr-queue-notice ") | not)
           and ((.body // "") | contains("<!-- vigil-") | not) then
        "A \(.updated_at // .created_at)"
      elif .event == "reviewed" and (.submitted_at // "") != "" then
        "A \(.submitted_at)"
      elif (.event == "head_ref_force_pushed" or .event == "ready_for_review"
            or .event == "convert_to_draft" or .event == "reopened")
           and (.created_at // "") != "" then
        "A \(.created_at)"
      elif .event == "labeled"
           and (.created_at // "") != ""
           and (.label.name // "") != $r
           and (.label.name // "") != $q then
        "A \(.created_at)"
      elif .event == "unlabeled"
           and (.created_at // "") != ""
           and (.label.name // "") != $q then
        "A \(.created_at)"
      else empty end
    )'
}

# What an approval covers. First sight of a label records the PR's head and a
# fingerprint of what it changes against the base, read from GitHub's compare
# of base...<that exact head SHA> (never the PR's current ref, which can move
# mid-tick). Per file: name, status, previous name, and only the patch's added
# and removed lines (no hunk headers, no context, both of which a clean base
# update can shift), so a clean base update leaves the fingerprint unchanged; a file with no patch (binary, or too large) contributes its blob
# SHA instead. A later head stays covered when the fingerprint matches across a
# GitHub base update, or when clean_base_merge_proof proves a clean base-merge
# chain from the pinned head (including across stacked-parent landings or
# clean agent-pushed base merges): commit metadata (committer name, message,
# even a web-flow signature) is author-controlled or API-mintable, so it cannot
# prove a commit was only a base update, whereas the verified merge content can.
# A removed-and-re-added label pins afresh.
# A missing state file reads as no pins; an unreadable one is an error, never
# "no pins", since that would re-approve whatever head is there now.
pinned() {  # <pr> <labelled-at> -> "<sha> <fingerprint>[ <provenance>]"
  [ -e "$STATE_FILE" ] || return 0
  [ -f "$STATE_FILE" ] && [ -r "$STATE_FILE" ] || return 1
  awk -v n="$1" -v l="$2" '$1 == n && $3 == l { h = ($5 != "" ? $2 " " $4 " " $5 : $2 " " $4) } END { if (h) print h }' "$STATE_FILE"
}
pin() {  # <pr> <sha> <labelled-at> <fingerprint> [provenance]
  [ "$DRY_RUN" = "1" ] && return 0
  mkdir -p "$(dirname "$STATE_FILE")" && echo "$1 $2 $3 $4${5:+ $5}" >>"$STATE_FILE"
}
# A label first seen after its pin window (the host slept, or ticks died) used
# to lapse, although its head had usually not moved. Nobody renews those
# labels once the owner's session has ended (2027-01-02: five PRs at once).
# GitHub's own record can still say which head the label covered:
#   - the review gate tagged a check run `unitares-review:<pr>:<head>` before
#     the label went on, so this exact commit was this PR's head by then
#     (GitHub stamps the time; post_check updates the run in place and keeps
#     it; a commit date, which the author controls, is never the proof);
#   - since the label there has been no commit (base updates included), force
#     push, branch deletion or restore, retarget, return to draft, close or
#     reopen. Leaving a head and coming back to it takes one of those;
#   - the head was not rewound between that sighting and the label. Otherwise
#     a plain fast-forward back onto it after the label would leave no event
#     (its commit date is older). The gate may post up to its 5-minute job
#     timeout after reading the head, so the check starts 10 minutes early.
# It reuses what the tick already read and never touches the label, so an
# operator's veto (removing it) cannot be undone. Anything missing or
# ambiguous leaves the label lapsed, as before.
# Returns 0 with proof, 1 without, 2 when the check runs could not be read.
late_pin_proof() {  # <pr-json> <pr> <labelled-at> <age-min> <approval_times output>
  local n="$2" at="$3" seen head
  [ "$LATE_PIN_MAX_MIN" -gt 0 ] && [ "$4" -le "$LATE_PIN_MAX_MIN" ] || return 1
  jq -e '.isCrossRepository == false' <<<"$1" >/dev/null 2>&1 || return 1
  ! operator_only "$1" >/dev/null || return 1
  # Same-second events are ambiguous and count as after the label.
  jq -eRn --arg at "$at" '
    def ts: test("^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:]{8}Z$");
    ($at | ts) and all(inputs | select(startswith("M ")) | .[2:]; ts and . < $at)' \
    <<<"$5" >/dev/null 2>&1 || return 1
  case "$review_runs_unreadable" in *" $n "*) return 2 ;; esac
  seen=$(awk -v n="$n" '$1 == n { print $2; exit }' <<<"$review_first_seen")
  [ -n "$seen" ] && [[ "$seen" < "$at" ]] || return 1
  head=$(jq -r '.headRefOid // ""' <<<"$1") || return 1
  jq -eRn --arg seen "$seen" --arg head "$head" '
    (($seen | fromdateiso8601) - 600 | todateiso8601) as $from
    | all(inputs | select(startswith("R ")) | split(" "); .[1] < $from or .[2] == $head)' \
    <<<"$5" >/dev/null 2>&1
}

MERGE_PROOF_NEG_FILE="$STATE_FILE.merge-proof-neg"
merge_proof_spent_sec=0
merge_proof_budget_cap="$MERGE_PROOF_TICK_BUDGET_SEC"
merge_proof_skip_strike=""  # "", "budget", or "policy"
# Prove that <head-sha> is reachable from <pinned-sha> by 1..CLEAN_MERGE_MAX_HOPS
# clean two-parent merges with BASE (zero manual edits or conflict resolutions,
# and no 3-way overlaps on second_family_paths).
# Exit codes: 0=clean, 1=definitive refusal (cached in MERGE_PROOF_NEG_FILE),
# 2=transient API/timeout/budget/unexpected error (never cached; Steps 0/2 defer
# and escalate after UNREADABLE_TICKS, Step 1 disarms fail-closed while holding the slot).
clean_base_merge_proof() {  # <pinned-sha> <head-sha>
  local verifier="$SCRIPT_DIR/verify_clean_base_merge.py" rc=0 glob cache_tag rem call_timeout shortened=0 t0 elapsed
  local -a args
  merge_proof_skip_strike=""
  [ -f "$verifier" ] || return 1
  command -v python3 >/dev/null 2>&1 || return 1
  cache_tag=$(printf '%s\n%s\n%s\n%s\n' "$BASE" "$CLEAN_MERGE_MAX_HOPS" "${auth_state:-none}" "$auth_globs" | shasum -a 256 | cut -c1-16)
  if [ -f "$MERGE_PROOF_NEG_FILE" ] && [ -r "$MERGE_PROOF_NEG_FILE" ] \
     && awk -v a="$1" -v b="$2" -v c="$cache_tag" \
          '$1 == a && $2 == b && $3 == c { f = 1; exit } END { exit !f }' "$MERGE_PROOF_NEG_FILE" 2>/dev/null; then
    return 1
  fi
  rem=$(( merge_proof_budget_cap - merge_proof_spent_sec ))
  if [ "$rem" -le 0 ]; then
    merge_proof_skip_strike="budget"
    return 2
  fi
  call_timeout="$MERGE_PROOF_TIMEOUT_SEC"
  if [ "$rem" -lt "$call_timeout" ]; then
    call_timeout="$rem"
    shortened=1
  fi
  args=(--repo "$REPO" --base "$BASE" --pinned "$1" --head "$2"
        --max-hops "$CLEAN_MERGE_MAX_HOPS" --timeout "$call_timeout")
  if [ "$auth_state" = "ok" ]; then
    while IFS= read -r glob; do
      [ -n "$glob" ] && args+=(--forbid-overlap-glob "$glob")
    done <<<"$auth_globs"
  elif [ "$auth_state" = "unreadable" ]; then
    args+=(--forbid-overlap-glob "*")
  fi
  t0=$SECONDS
  python3 "$verifier" "${args[@]}" >/dev/null || rc=$?
  elapsed=$(( SECONDS - t0 ))
  merge_proof_spent_sec=$(( merge_proof_spent_sec + elapsed ))
  case "$rc" in
    0|1) ;;
    *) rc=2 ;;
  esac
  if [ "$rc" -eq 2 ] && [ "$shortened" -eq 1 ] && [ "$elapsed" -ge "$call_timeout" ]; then
    merge_proof_skip_strike="budget"
    return 2
  fi
  if [ "$rc" -eq 1 ] && [ "$auth_state" = "unreadable" ]; then
    merge_proof_skip_strike="policy"
    return 2
  fi
  if [ "$rc" -eq 1 ] && [ "$DRY_RUN" != "1" ]; then
    mkdir -p "$(dirname "$MERGE_PROOF_NEG_FILE")" 2>/dev/null \
      && echo "$1 $2 $cache_tag" >>"$MERGE_PROOF_NEG_FILE" 2>/dev/null || true
  fi
  return "$rc"
}
# Returns 0 if <slot>/<head> already escalated past UNREADABLE_TICKS, re-invoking
# deduplicated notify so a failed comment post on the escalation tick recovers.
merge_proof_locked_out() {  # <slot> <pr-json> <stage> <n> <head> <pinned-sha> <label> <reason-key> <last-act>
  local slot="$1" pr_json="$2" stage="$3" pr_n="$4" pr_head="$5" pin_sha="$6" lbl="$7" rkey="$8" lact="$9" tries
  tries=$(unreadable_ticks "$slot" "$pr_head")
  [ "$tries" -ge "$UNREADABLE_TICKS" ] || return 1
  log "#$pr_n clean base merge verification from ${pin_sha:0:8} to ${pr_head:0:8} previously failed across $tries ticks; skipped"
  notify "$pr_n" "$rkey" "$pr_head" "skipped: clean base-merge verification from \`${pin_sha:0:8}\` to \`${pr_head:0:8}\` failed or timed out across $tries consecutive checks. Once validation passes on \`${pr_head:0:8}\`, renew the \`$lbl\` label (remove it, then add it)."
  record_observation "$pr_json" "$stage" automation_broken "$rkey" "clean base merge verification unreadable across $tries checks; renew $lbl" "$lact"
  return 0
}
# Handle a transient exit-2 merge proof in Step 0 / Step 2:
# - per-tick budget exhaustion or unreadable review policy defers without
#   recording strikes against the PR so recovery is automatic next tick;
# - otherwise record_unreadable escalates after UNREADABLE_TICKS with one notice
#   and stops re-running the slow proof on subsequent ticks for the same head.
handle_unreadable_merge_proof() {  # <slot> <pr-json> <stage> <n> <head> <pinned-sha> <label> <reason-key> <last-act>
  local slot="$1" pr_json="$2" stage="$3" pr_n="$4" pr_head="$5" pin_sha="$6" lbl="$7" rkey="$8" lact="$9" tries
  if [ "$merge_proof_skip_strike" = "budget" ]; then
    log "#$pr_n clean base merge verification deferred: per-tick proof budget (${merge_proof_budget_cap}s) exhausted"
    record_observation "$pr_json" "$stage" automation_broken "$rkey" "clean base merge verification deferred: per-tick proof budget exhausted" "$lact"
    return 0
  fi
  if [ "$merge_proof_skip_strike" = "policy" ]; then
    log "#$pr_n clean base merge verification from ${pin_sha:0:8} to ${pr_head:0:8} temporarily unreadable (review policy unreadable); skipped"
    record_observation "$pr_json" "$stage" automation_broken "$rkey" "clean base merge verification deferred: review policy unreadable" "$lact"
    return 0
  fi
  if ! record_unreadable "$slot" "$pr_head"; then
    log "#$pr_n clean base merge verification from ${pin_sha:0:8} to ${pr_head:0:8} temporarily unreadable, and state could not be recorded ($UNREADABLE_FILE); skipped"
    record_observation "$pr_json" "$stage" automation_broken "$rkey" "clean base merge verification temporarily unreadable" "$lact"
    return 0
  fi
  tries=$(unreadable_ticks "$slot" "$pr_head")
  if [ "$tries" -ge "$UNREADABLE_TICKS" ]; then
    log "#$pr_n clean base merge verification from ${pin_sha:0:8} to ${pr_head:0:8} unreadable across $tries ticks; skipped"
    notify "$pr_n" "$rkey" "$pr_head" "skipped: clean base-merge verification from \`${pin_sha:0:8}\` to \`${pr_head:0:8}\` failed or timed out across $tries consecutive checks. Once validation passes on \`${pr_head:0:8}\`, renew the \`$lbl\` label (remove it, then add it)."
    record_observation "$pr_json" "$stage" automation_broken "$rkey" "clean base merge verification unreadable across $tries checks; renew $lbl" "$lact"
  else
    log "#$pr_n clean base merge verification from ${pin_sha:0:8} to ${pr_head:0:8} temporarily unreadable ($tries of $UNREADABLE_TICKS); skipped"
    record_observation "$pr_json" "$stage" automation_broken "$rkey" "clean base merge verification temporarily unreadable ($tries/$UNREADABLE_TICKS)" "$lact"
  fi
}
update_pr_branch() {  # <pr> <expected-head-sha>
  act gh api -X PUT "repos/$REPO/pulls/$1/update-branch" -f "expected_head_sha=$2"
}
# <head-sha>. GitHub's compare lists at most 300 files; a list that long may
# be cut short, so it fails, and so does the approval that depends on it.
fingerprint() {
  gh api "repos/$REPO/compare/$BASE...$1" 2>/dev/null | jq -er '
    if (.files | length) >= 300 then error("too many files") else . end
    | [.files[] | {f: .filename, s: .status, prev: .previous_filename,
                   p: (if .patch then (.patch | split("\n") | map(select(startswith("+") or startswith("-"))) | join("\n"))
                       else .sha end)}]
    | tojson' 2>/dev/null | shasum -a 256 | cut -c1-64
}

# An armed, labelled PR whose head has moved since its pin stays armed when a
# GitHub base update preserves its fingerprint, or when clean_base_merge_proof
# verifies a clean base-merge chain (required whenever a non-updater commit
# postdates the label, even if the fingerprint matches).
# --match-head-commit binds only the arming; a push after it would otherwise
# merge. With no pin (armed by hand, or state lost) it is left alone.
# Returns 0=approved, 1=changed/unverified, 2=transient proof error (disarm + hold).
still_approved() {  # <pr> <head>
  local times at pushed_at line sha fp prov now rc=0
  times=$(approval_times "$1") || return 1
  at=$({ grep '^L ' <<<"$times" || true; } | cut -d' ' -f2 | sort | tail -1)
  pushed_at=$({ grep '^C ' <<<"$times" || true; } | cut -d' ' -f2 | sort | tail -1)
  [ -n "$at" ] || return 0
  line=$(pinned "$1" "$at") || return 1
  [ -n "$line" ] || return 0
  read -r sha fp prov <<<"$line"
  [ "$sha" = "$2" ] && return 0
  now=$(fingerprint "$2") || return 1
  if [ -n "$pushed_at" ] && [[ "$pushed_at" > "$at" ]]; then
    clean_base_merge_proof "$sha" "$2" || rc=$?
    if [ "$rc" -eq 0 ]; then
      pin "$1" "$2" "$at" "$now" clean_merge || return 1
      return 0
    fi
    return "$rc"
  fi
  if [ "$now" = "$fp" ]; then
    pin "$1" "$2" "$at" "$now" || return 1
    return 0
  fi
  clean_base_merge_proof "$sha" "$2" || rc=$?
  if [ "$rc" -eq 0 ]; then
    pin "$1" "$2" "$at" "$now" clean_merge || return 1
    return 0
  fi
  return "$rc"
}

# Prints the latest label time, or nothing when there is no label event;
# fails (2) when the timeline cannot be read, which is not the same thing.
# <pr-json> -> space-separated "<check>=<state>" for each required check that
# is not SUCCESS; empty when all passed. MISSING and PENDING are normal for
# about a minute after a base update, while the review gate re-evaluates.
has_capability_classification() {
  jq -e '((.body // "") | test("\\b(?:classification|class)(?:\\*{1,2}|_{1,2})?\\s*:\\s*[*_` ]*capability\\b"; "i"))' <<<"$1" >/dev/null 2>&1
}

unmet_required_checks() {
  local check state unmet="" checks="$REQUIRED_CHECKS" auth="" cap_req="" cap_why=""
  # Review is advisory, except on an auth/second-family path (auth_path below)
  # or a PR declaring Classification: capability: there it is required whatever
  # PR_QUEUE_REQUIRED_CHECKS says.
  if has_capability_classification "$1"; then
    cap_req="1"
  fi
  case " $checks " in
    *" review "*) ;;
    *)
      if auth=$(auth_path "$(jq -r .headRefOid <<<"$1")"); then
        checks+=" review"
      else
        auth=""
        if [ -n "$cap_req" ]; then
          checks+=" review"
        fi
      fi ;;
  esac
  for check in $checks; do
    state=$(q -r --arg c "$check" '[rollup[] | select((.name // .context) == $c)
             | (.conclusion // .state // "") | if . == "" then "PENDING" else . end]
             | if length == 0 then "MISSING" elif all(. == "SUCCESS") then "SUCCESS"
               else map(select(. != "SUCCESS")) | .[0] end' <<<"$1")
    if [ "$state" = "SUCCESS" ]; then
      if [ "$check" = "review" ] && [ -n "$cap_req" ]; then
        if cap_why=$(capability_review_unverified \
             "$(jq -r .number <<<"$1")" \
             "$(jq -r .headRefOid <<<"$1")" \
             "$1"); then
          unmet+=" review=PENDING ($cap_why)"
        fi
      fi
      continue
    fi
    unmet+=" $check=$state"
    [ "$check" = "review" ] && [ -n "$auth" ] && unmet+=" (required on an auth path: $auth)"
    [ "$check" = "review" ] && [ -z "$auth" ] && [ -n "$cap_req" ] && unmet+=" (required on a capability PR)"
  done
  echo "${unmet# }"
}

# Succeeds when every unmet required check is a failing non-review check, so an
# unretried behind PR can update onto the current base for a fresh CI run
# instead of skipping without update or retry.
unmet_only_failing_non_review() {  # <unmet-string>
  local tok
  [ -n "$1" ] || return 1
  case " $1 " in
    *" could not be read"*|*" could not be checked"*|*" review="*) return 1 ;;
  esac
  for tok in $1; do
    case "$tok" in
      *=FAILURE|*=TIMED_OUT|*=CANCELLED|*=STARTUP_FAILURE|*=ERROR) ;;
      *) return 1 ;;
    esac
  done
  return 0
}

# <pr-json> -> space-separated "<check>=<state>" for each fast preflight check
# that has not concluded SUCCESS on this head; empty when review may be requested.
unmet_review_preflight_checks() {
  local check state unmet="" checks=""
  if [ -n "$REVIEW_PREFLIGHT_CHECKS_SET" ]; then
    checks="$REVIEW_PREFLIGHT_CHECKS"
  else
    case " $REQUIRED_CHECKS " in
      *" smoke "*) checks="smoke" ;;
      *)
        if [ -n "${FLEET_QUEUE_REQUIRED_CHECKS:-}" ] \
           && jq -e 'type == "array" and any(.[]; . == "smoke")' <<<"$FLEET_QUEUE_REQUIRED_CHECKS" >/dev/null 2>&1; then
          checks="smoke"
        elif q -e '[rollup[] | select((.name // .context) == "smoke")] | length > 0' <<<"$1" >/dev/null; then
          checks="smoke"
        fi ;;
    esac
  fi
  while IFS= read -r check; do
    [ -n "$check" ] || continue
    state=$(q -r --arg c "$check" '[rollup[] | select((.name // .context) == $c)
             | (.conclusion // .state // "") | if . == "" then "PENDING" else . end]
             | if length == 0 then "MISSING" elif all(. == "SUCCESS") then "SUCCESS"
               else map(select(. != "SUCCESS")) | .[0] end' <<<"$1")
    [ "$state" = "SUCCESS" ] && continue
    unmet+=" $check=$state"
  done < <(printf '%s\n' "$checks" | tr ' \t' '\n')
  echo "${unmet# }"
}

# A diff touching one of review_policy.json's second_family_paths (the auth
# and identity surfaces) needs `review` to pass before the queue arms it, even
# with review otherwise advisory: on those files the review gate is what
# enforces the two-family rule, and a NEUTRAL (unreviewed) check would let one
# through with no review at all (operator decision, 2026-10-08, when #2684
# made review advisory). The policy is read from the base through GitHub, as
# CI reads it, so a PR cannot drop itself from the list. Fails closed: an
# unreadable policy or diff counts as an auth path. PR_QUEUE_REVIEW_POLICY
# names a local file instead (tests; "" disables). Read once per tick.
REVIEW_POLICY_PATH_IN_REPO="scripts/dev/review_policy.json"
auth_globs=""
auth_state=""  # "", "ok", "off" or "unreadable"
load_review_policy() {
  [ -n "$auth_state" ] && return 0
  local raw="" encoded=""
  if [ -n "${PR_QUEUE_REVIEW_POLICY+set}" ]; then
    if [ -z "$PR_QUEUE_REVIEW_POLICY" ]; then auth_state="off"; return 0; fi
    raw=$(cat "$PR_QUEUE_REVIEW_POLICY" 2>/dev/null)
  elif [ -n "$tick_base_sha" ]; then
    encoded=$(gh_read_once_retry gh api "repos/$REPO/contents/$REVIEW_POLICY_PATH_IN_REPO?ref=$tick_base_sha" --jq .content) \
      && [ -n "$encoded" ] \
      && raw=$(base64 -d <<<"$encoded" 2>/dev/null) || raw=""
  fi
  auth_globs=$(jq -er '.second_family_paths | if length > 0 then .[] else error end' <<<"$raw" 2>/dev/null) \
    && auth_state="ok" || auth_state="unreadable"
}
auth_path() {  # <head-sha> -> prints the auth path it touches; fails when none
  [ "$auth_state" = "off" ] && return 1
  [ "$auth_state" = "ok" ] || { echo "the review policy could not be read"; return 0; }
  local cmp
  cmp=$(gh_read_once_retry gh api "repos/$REPO/compare/${tick_base_sha:-$BASE}...$1") \
    && jq -e '(.files | length) < 300' <<<"$cmp" >/dev/null 2>&1 \
    || { echo "its diff could not be checked"; return 0; }
  second_family_file "$cmp"
}
second_family_file() {  # <compare-json> -> prints the first file on the policy's globs; fails when none
  local file glob
  while IFS= read -r file; do
    [ -n "$file" ] || continue
    while IFS= read -r glob; do
      # Unquoted on purpose: a glob, and `*` matches `/` here as fnmatch does in review_gate.py.
      # shellcheck disable=SC2053
      [ -n "$glob" ] && [[ "$file" == $glob ]] && { echo "$file"; return 0; }
    done <<<"$auth_globs"
  done < <(jq -r '.files[] | .filename, (.previous_filename // empty)' <<<"$1")
  return 1
}

# The label is best-effort (CI tolerates failing to apply it), so before
# arming, the queue checks the diff itself against the same manifest CI uses
# (scripts/dev/check_governance_sensitivity.sh's --diff rules: diff-line regex
# matching plus Python AST declaration-span overlap across merge-base and HEAD
# snapshots fetched via GitHub contents API), read from GitHub's compare of
# base...<head>. It fails closed: a 300+-file compare or a matched file with no
# patch counts as hand-merge only, while an unreadable manifest, compare, or
# Python snapshot holds briefly without posting false sensitivity notices and
# escalates after PR_QUEUE_UNREADABLE_TICKS ticks.
# The manifest is read from the base branch through GitHub, not from this
# script's checkout: the deploy tree can lag master, and CI judges against
# master's manifest. PR_QUEUE_SENSITIVITY_MANIFEST names a local file instead
# (tests; "" disables the manifest match, though while delegation is on the
# label and the hand-merge-only files are still judged). Read once per tick.
MANIFEST_PATH_IN_REPO="scripts/dev/governance_sensitivity_manifest.tsv"
manifest_rows=""
manifest_state=""  # "", "ok" or "unreadable"
base_sha=""        # the base's commit this tick judges against, for rules and diff alike
load_manifest() {
  [ -n "$manifest_state" ] && return 0
  local encoded=""
  if [ -n "${PR_QUEUE_SENSITIVITY_MANIFEST+set}" ]; then
    if [ -z "$PR_QUEUE_SENSITIVITY_MANIFEST" ]; then manifest_state="off"; return 0; fi
    manifest_rows=$(cat "$PR_QUEUE_SENSITIVITY_MANIFEST" 2>/dev/null) && manifest_state="ok" || manifest_state="unreadable"
  else
    # Pin the base once, so a merge mid-tick cannot pair new rules with an
    # old diff or the reverse.
    base_sha="$tick_base_sha"
    [ -n "$base_sha" ] \
      && encoded=$(gh_read_once_retry gh api "repos/$REPO/contents/$MANIFEST_PATH_IN_REPO?ref=$base_sha" --jq .content) \
      && [ -n "$encoded" ] \
      && manifest_rows=$(base64 -d <<<"$encoded" 2>/dev/null) \
      && [ -n "$manifest_rows" ] && manifest_state="ok" || manifest_state="unreadable"
  fi
}

# Fetch and cache a repository file snapshot at <ref> via GitHub's contents API.
# Prints the local file path; returns 1 when unreadable (fail closed).
fetch_repo_snapshot() {
  local cache_dir="$1" ref="$2" repo_path="$3" key dest encoded=""
  [ -n "$ref" ] && [ -n "$repo_path" ] || return 1
  key=$(printf '%s\0%s' "$ref" "$repo_path" | python3 -c 'import hashlib, sys; print(hashlib.sha256(sys.stdin.buffer.read()).hexdigest())') || return 1
  dest="$cache_dir/$key.py"
  if [ -f "$dest" ]; then
    printf '%s\n' "$dest"
    return 0
  fi
  encoded=$(gh_read_once_retry gh api "repos/$REPO/contents/$repo_path?ref=$ref" --jq 'select(.encoding == "base64") | .content // empty') || return 1
  [ -n "$encoded" ] || return 1
  printf '%s' "$encoded" | python3 -c '
import base64
import binascii
import sys
from pathlib import Path

raw = "".join(sys.stdin.read().split())
if not raw:
    sys.exit(1)
try:
    data = base64.b64decode(raw, validate=True)
except (binascii.Error, ValueError):
    sys.exit(1)
Path(sys.argv[1]).write_bytes(data)
' "$dest" || return 1
  printf '%s\n' "$dest"
}

# Check whether any changed line in a unified diff patch falls inside the
# Python AST declaration span of a manifest symbol in merge-base or HEAD.
# Exit 0: hit (or unparseable touched Python file, failing closed).
# Exit 1: no hit.
# Exit 2: needed snapshot could not be read from GitHub (caller -> unreadable-diff).
# Exit 3: python3 unavailable (caller -> hand).
sensitive_python_ast_match() {
  local cache_dir="$1" symbol="$2" patch="$3" status="$4" old_rev="$5" old_path="$6" new_rev="$7" new_path="$8"
  command -v python3 >/dev/null 2>&1 || return 3
  local patch_file="$cache_dir/current.patch"
  printf '%s' "$patch" > "$patch_file"
  local sides need_old need_new old_file="" new_file=""
  sides=$(python3 - "$patch_file" "$symbol" <<'PY'
from pathlib import Path
import re
import sys

IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

syms = [s for s in sys.argv[2].split("|") if IDENT_RE.match(s)]
if not syms:
    print("0 0")
    sys.exit(0)

has_old = False
has_new = False
old_rem = 0
new_rem = 0
for line in Path(sys.argv[1]).read_text(encoding="utf-8", errors="replace").splitlines():
    if old_rem == 0 and new_rem == 0:
        m = HUNK_RE.match(line)
        if m:
            old_rem = int(m.group(2)) if m.group(2) is not None else 1
            new_rem = int(m.group(4)) if m.group(4) is not None else 1
        continue
    if line.startswith("\\"):
        continue
    if line.startswith("-"):
        has_old = True
        old_rem = max(0, old_rem - 1)
    elif line.startswith("+"):
        has_new = True
        new_rem = max(0, new_rem - 1)
    elif line.startswith(" "):
        old_rem = max(0, old_rem - 1)
        new_rem = max(0, new_rem - 1)
    else:
        old_rem = 0
        new_rem = 0
        m = HUNK_RE.match(line)
        if m:
            old_rem = int(m.group(2)) if m.group(2) is not None else 1
            new_rem = int(m.group(4)) if m.group(4) is not None else 1
print(f"{1 if has_old else 0} {1 if has_new else 0}")
PY
  ) || return 2
  read -r need_old need_new <<<"$sides"
  if [ "$need_old" = "0" ] && [ "$need_new" = "0" ]; then
    return 1
  fi
  if [ "$need_old" = "1" ] && [ "$status" != "added" ]; then
    old_file=$(fetch_repo_snapshot "$cache_dir" "$old_rev" "$old_path") || return 2
  fi
  if [ "$need_new" = "1" ] && [ "$status" != "removed" ]; then
    new_file=$(fetch_repo_snapshot "$cache_dir" "$new_rev" "$new_path") || return 2
  fi
  python3 - "$patch_file" "$symbol" "$old_file" "$new_file" <<'PY'
from __future__ import annotations

import ast
from pathlib import Path
import re
import sys

IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

patch_path = Path(sys.argv[1])
syms = {s for s in sys.argv[2].split("|") if IDENT_RE.match(s)}
old_file = sys.argv[3]
new_file = sys.argv[4]
if not syms:
    sys.exit(1)

old_lines: set[int] = set()
new_lines: set[int] = set()
old_ln = 0
new_ln = 0
old_rem = 0
new_rem = 0
for line in patch_path.read_text(encoding="utf-8", errors="replace").splitlines():
    if old_rem == 0 and new_rem == 0:
        m = HUNK_RE.match(line)
        if m:
            old_ln = int(m.group(1))
            old_rem = int(m.group(2)) if m.group(2) is not None else 1
            new_ln = int(m.group(3))
            new_rem = int(m.group(4)) if m.group(4) is not None else 1
        continue
    if line.startswith("\\"):
        continue
    if line.startswith("-"):
        old_lines.add(old_ln)
        old_ln += 1
        old_rem = max(0, old_rem - 1)
    elif line.startswith("+"):
        new_lines.add(new_ln)
        new_ln += 1
        new_rem = max(0, new_rem - 1)
    elif line.startswith(" "):
        old_ln += 1
        new_ln += 1
        old_rem = max(0, old_rem - 1)
        new_rem = max(0, new_rem - 1)
    else:
        old_rem = 0
        new_rem = 0
        m = HUNK_RE.match(line)
        if m:
            old_ln = int(m.group(1))
            old_rem = int(m.group(2)) if m.group(2) is not None else 1
            new_ln = int(m.group(3))
            new_rem = int(m.group(4)) if m.group(4) is not None else 1


def _target_names(target: ast.AST) -> set[str]:
    names: set[str] = set()
    if isinstance(target, ast.Name):
        names.add(target.id)
    elif isinstance(target, (ast.Tuple, ast.List)):
        for elt in target.elts:
            names.update(_target_names(elt))
    elif isinstance(target, ast.Starred):
        names.update(_target_names(target.value))
    return names


def _node_span(node: ast.stmt) -> tuple[int, int]:
    decs = getattr(node, "decorator_list", ())
    start = min([node.lineno] + [d.lineno for d in decs])
    end = node.end_lineno if node.end_lineno is not None else node.lineno
    return (start, end)


def _declaration_spans(tree: ast.Module) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if stmt.name in syms:
                spans.append(_node_span(stmt))
        elif isinstance(stmt, ast.ClassDef):
            if stmt.name in syms:
                spans.append(_node_span(stmt))
            for cstmt in stmt.body:
                if isinstance(cstmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if cstmt.name in syms:
                        spans.append(_node_span(cstmt))
                    if isinstance(cstmt, ast.FunctionDef) and cstmt.name == "__init__":
                        params = list(cstmt.args.posonlyargs) + list(cstmt.args.args)
                        if params:
                            recv = params[0].arg
                            for istmt in cstmt.body:
                                attr_name: str | None = None
                                if (
                                    isinstance(istmt, ast.Assign)
                                    and len(istmt.targets) == 1
                                    and isinstance(istmt.targets[0], ast.Attribute)
                                    and isinstance(istmt.targets[0].value, ast.Name)
                                    and istmt.targets[0].value.id == recv
                                ):
                                    attr_name = istmt.targets[0].attr
                                elif (
                                    isinstance(istmt, ast.AnnAssign)
                                    and isinstance(istmt.target, ast.Attribute)
                                    and isinstance(istmt.target.value, ast.Name)
                                    and istmt.target.value.id == recv
                                ):
                                    attr_name = istmt.target.attr
                                if attr_name in syms:
                                    spans.append(_node_span(istmt))
                elif isinstance(cstmt, ast.Assign):
                    if any(_target_names(t) & syms for t in cstmt.targets):
                        spans.append(_node_span(cstmt))
                elif isinstance(cstmt, ast.AnnAssign):
                    if _target_names(cstmt.target) & syms:
                        spans.append(_node_span(cstmt))
        elif isinstance(stmt, ast.Assign):
            if any(_target_names(t) & syms for t in stmt.targets):
                spans.append(_node_span(stmt))
        elif isinstance(stmt, ast.AnnAssign):
            if _target_names(stmt.target) & syms:
                spans.append(_node_span(stmt))
    return spans


def _check_file(path_str: str, changed: set[int]) -> bool:
    if not path_str or not changed:
        return False
    try:
        tree = ast.parse(Path(path_str).read_bytes(), filename=path_str)
    except (SyntaxError, ValueError):
        return True
    spans = _declaration_spans(tree)
    return any(start <= ln <= end for ln in changed for start, end in spans)


if _check_file(old_file, old_lines) or _check_file(new_file, new_lines):
    sys.exit(0)
sys.exit(1)
PY
}
# <pr-json> -> "<class><TAB><why>"; fails when the PR is not sensitive.
#   unreadable-manifest  the base manifest could not be read this tick
#   unreadable-diff      the PR compare could not be read this tick
#   hand                 the queue will not arm it: delegation is off (the
#                        operator merges it), or a 300+-file compare / omitted
#                        patch prevents inspection (an agent lands it, hand_lander)
#   reserved             it touches a HAND_MERGE_ONLY_PATHS file
#   unreviewed           the review policy does not put this diff under
#                        two-family review, so a passing `review` would not show
#                        two families
#   delegable            the queue may land it once delegation_blocker clears
# Every manifest row is read before deciding, so one matched file with no
# patch fails the whole diff closed even when another row matched first.
sensitive_verdict() {
  local label="" cmp path symbol why file patch hit=""
  local old_rev="" head_sha="" status="" old_path="" new_path="" ast_cache_dir="" ast_rc=0
  case " $OPERATOR_ONLY_LABELS " in
    *" $SENSITIVE_LABEL "*)
      jq -e --arg l "$SENSITIVE_LABEL" 'any(.labels[]?; .name == $l)' <<<"$1" >/dev/null && label=1 ;;
  esac
  load_manifest
  if [ "$manifest_state" = "off" ]; then
    # The manifest check is disabled. With delegation off nothing is left to
    # judge; with it on, the label and the hand-merge-only files still count.
    [ "$SENSITIVE_DELEGATED" = "0" ] && return 1
  elif [ "$manifest_state" != "ok" ]; then
    printf 'unreadable-manifest\tthe sensitivity manifest could not be read\n'; return 0
  fi
  head_sha=$(jq -r '.headRefOid // empty' <<<"$1")
  cmp=$(gh_read_once_retry gh api "repos/$REPO/compare/${base_sha:-$BASE}...$head_sha") \
    && jq -e '(.files | type) == "array"' <<<"$cmp" >/dev/null 2>&1 \
    || { printf 'unreadable-diff\tits diff could not be checked\n'; return 0; }
  jq -e '(.files | length) < 300' <<<"$cmp" >/dev/null 2>&1 \
    || { printf 'hand\tits diff has 300+ files and could not be checked in full\n'; return 0; }
  old_rev=$(jq -r --arg fb "${base_sha:-$BASE}" '.merge_base_commit.sha // $fb' <<<"$cmp")
  if [ "$manifest_state" = "ok" ]; then
    while IFS=$'\t' read -r path symbol why; do
      [ -n "$path" ] || continue
      file=$(jq -c --arg p "$path" 'first(.files[] | select(.filename == $p or .previous_filename == $p)) // empty' <<<"$cmp")
      [ -n "$file" ] || continue
      if [ "$symbol" = "-" ]; then
        [ -n "$hit" ] || hit="$path"
        continue
      fi
      status=$(jq -r '.status // "modified"' <<<"$file")
      old_path=$(jq -r '.previous_filename // .filename' <<<"$file")
      new_path=$(jq -r '.filename' <<<"$file")
      if [ "$status" = "renamed" ] && [ "$old_path" = "$path" ] && [ "$new_path" != "$path" ]; then
        [ -n "$hit" ] || hit="$path"
        continue
      fi
      patch=$(jq -r '.patch // empty' <<<"$file")
      if [ -z "$patch" ]; then
        [ -n "$ast_cache_dir" ] && rm -rf "$ast_cache_dir"
        printf 'hand\t%s (no patch to check)\n' "$path"
        return 0
      fi
      if grep -E '^[+-][^+-]' <<<"$patch" | grep -Eq -- "$symbol"; then
        [ -n "$hit" ] || hit="$path"
        continue
      fi
      if [ -z "$hit" ] && [[ "$path" == *.py ]]; then
        if [ -z "$ast_cache_dir" ]; then
          ast_cache_dir=$(mktemp -d "${TMPDIR:-/tmp}/pr-queue-ast.XXXXXX")
        fi
        ast_rc=0
        sensitive_python_ast_match "$ast_cache_dir" "$symbol" "$patch" "$status" "$old_rev" "$old_path" "$head_sha" "$new_path" || ast_rc=$?
        if [ "$ast_rc" -eq 0 ]; then
          hit="$path"
        elif [ "$ast_rc" -eq 2 ]; then
          rm -rf "$ast_cache_dir"
          printf 'unreadable-diff\t%s (file contents could not be read for AST check)\n' "$path"
          return 0
        elif [ "$ast_rc" -eq 3 ]; then
          rm -rf "$ast_cache_dir"
          printf 'hand\t%s (python3 unavailable for AST check)\n' "$path"
          return 0
        fi
      fi
    done < <(grep -v '^#' <<<"$manifest_rows" | grep -v '^[[:space:]]*$')
    [ -n "$ast_cache_dir" ] && rm -rf "$ast_cache_dir"
  fi
  if [ "$SENSITIVE_DELEGATED" = "0" ]; then
    # The old rule. The label never reaches here: operator_only took it.
    [ -n "$hit" ] || return 1
    printf 'hand\t%s\n' "$hit"; return 0
  fi
  for path in $HAND_MERGE_ONLY_PATHS; do
    jq -e --arg p "$path" 'any(.files[]; .filename == $p or .previous_filename == $p)' <<<"$cmp" >/dev/null \
      && { printf 'reserved\t%s\n' "$path"; return 0; }
  done
  [ -n "$hit" ] || [ -z "$label" ] || hit="labelled $SENSITIVE_LABEL"
  [ -n "$hit" ] || return 1
  [ "$auth_state" = "ok" ] && second_family_file "$cmp" >/dev/null \
    || { printf 'unreviewed\t%s\n' "$hit"; return 0; }
  printf 'delegable\t%s\n' "$hit"
}

# <pr-json> -> the effect on pause and verdict rates the body states; fails
# when it states none. A line starting `Expected effect:` with at least 20
# characters of text that is not a placeholder (an angle-bracketed template
# slot, TBD, TODO, n/a, unknown); the last such line wins.
expected_effect() {
  jq -er '[(.body // "") | splits("\\r?\\n")
           | capture("^Expected effect:[ \\t]*(?<v>.*?)[ \\t]*$"; "i") | .v
           | select(length >= 20
                    and (test("^<|^[\\[({`*_ ]*((tbd|todo|n/?a|fill( in)?|placeholder|unknown)([^a-z0-9]|$)|\\.\\.\\.)"; "i") | not))]
          | last // empty' <<<"$1"
}

# <pr-json> <labelled-at> -> "<key><TAB><what is missing>" while a delegable PR
# may not land yet; fails once the body states its effect and the veto window
# has passed. `review` is required separately, where the checks are read. A
# label time that cannot be read as a past time counts as a window still open.
delegation_blocker() {
  local held ends
  if [ "$REQUIRE_EFFECT" = "1" ]; then
    expected_effect "$1" >/dev/null || { printf 'effect\tits body has no Expected effect: line\n'; return 0; }
  fi
  held=$(minutes_since "$2" 2>/dev/null) || held=""
  case "$held" in
    ''|*[!0-9]*) printf 'unread\tthe time of its %s label could not be read\n' "$LABEL"; return 0 ;;
  esac
  # A comparison that cannot be made counts as a window still open.
  if ! [ "$held" -ge "$VETO_WINDOW_MIN" ] 2>/dev/null; then
    ends=$(jq -rn --arg d "$2" --argjson m "$VETO_WINDOW_MIN" '(($d | fromdateiso8601) + $m * 60) | todate')
    printf 'window\tits veto window is open until %s\n' "$ends"; return 0
  fi
  return 1
}

latest_label_time() {
  local t
  t=$(approval_times "$1") || return 2
  { grep '^L ' <<<"$t" || true; } | cut -d' ' -f2 | sort | tail -1
}

# <pr> <head-sha> -> why this PR's `review` on this head does not show two
# model families; fails when it does, or when the head has no `review` check
# yet (the required checks report that). A check run lives on a commit, not a
# PR, so two open PRs on one head share their runs. review_gate.py post_check
# tags each run `unitares-review:<pr>:<head>`; a run tagged for another PR
# never decides this one. A head carrying only other PRs' runs has not reported
# for this one: that is no waiver, and the required checks read it as MISSING
# and wait (the rollup replacement above). The review gate turns `review` green on ONE family when
# an operator waiver covers the second, and says so in the check's title
# ("second family waived by the operator", review_gate.py apply_waiver). The
# ruling asks for two families, and a waiver of the second review is not a
# waiver of that, so the queue does not arm a waived head: it waits, and arms
# once a second family's review passes on the head. Unreadable: the same.
review_waived() {
  local runs title
  runs=$(review_check_runs "$2") || { echo "its review check could not be read"; return 0; }
  # Keep this PR's runs. On a head with no tagged run, every run predates the
  # tag and is read as before; once one is tagged, only this PR's tag counts.
  runs=$(jq -c --arg id "unitares-review:$1:$2" \
           '[.check_runs[] | select(.name == "review")] as $all
            | (any($all[]; (.external_id // "") != "")) as $tagged
            | .check_runs = [$all[] | select(if $tagged then .external_id == $id else true end)]' <<<"$runs") \
    || { echo "its review check could not be read"; return 0; }
  # The run that decides, chosen as `rollup` chooses it: skipped runs (a
  # workflow that also fires on `labeled` adds one) never count, and the
  # newest of the rest by start time wins. One still running has no verdict
  # to read; the required checks report it as pending.
  title=$(jq -r '[.check_runs[] | select(.name == "review" and (.conclusion // "") != "skipped")]
                 | sort_by([(.started_at // .completed_at // ""), (.completed_at // "")]) | last
                 | if . == null or (.status // "completed") != "completed" then "" else (.output.title // "") end' <<<"$runs")
  grep -qi 'waived' <<<"$title" && { echo "its review passed on an operator waiver, not on two model families"; return 0; }
  return 1
}

# <pr> <head-sha> <pr-json> -> prints why the PR's passing `review` check does
# not prove review-gate evaluated this exact body under capability rules; fails
# (returns 1) when verified. Closes the race where an unlisted PR is edited
# from fix -> capability (before or during a tick) while a prior single-family
# review=SUCCESS check run is still on the head.
capability_review_unverified() {
  local runs body_sha marker deciding conclusion summary
  runs=$(review_check_runs "$2") || { echo "its review check could not be read for capability verification"; return 0; }
  runs=$(jq -c --arg id "unitares-review:$1:$2" \
           '[.check_runs[] | select(.name == "review")] as $all
            | (any($all[]; (.external_id // "") != "")) as $tagged
            | .check_runs = [$all[] | select(if $tagged then .external_id == $id else true end)]' <<<"$runs") \
    || { echo "its review check could not be read for capability verification"; return 0; }
  deciding=$(jq -c '[.check_runs[] | select(.name == "review" and (.conclusion // "") != "skipped")]
                    | sort_by([(.started_at // .completed_at // ""), (.completed_at // "")]) | last // empty' <<<"$runs")
  if [ -z "$deciding" ] || [ "$(jq -r '.status // "completed"' <<<"$deciding")" != "completed" ]; then
    echo "review check for the current capability PR body is still pending"
    return 0
  fi
  conclusion=$(jq -r '(.conclusion // "") | ascii_downcase' <<<"$deciding")
  if [ -n "$conclusion" ] && [ "$conclusion" != "success" ]; then
    echo "review check has not passed for the current capability PR body (conclusion=$conclusion)"
    return 0
  fi
  # Use `jq -j` directly into shasum so trailing newlines in `.body` are never
  # stripped by bash command substitution, matching review_gate.py's UTF-8 SHA-256.
  body_sha=$(jq -j '.body // ""' <<<"$3" | shasum -a 256 | cut -c1-16)
  marker="<!-- unitares-review-check body_sha256=${body_sha} capability=1 -->"
  summary=$(jq -r '.output.summary // ""' <<<"$deciding")
  if ! grep -Fq -- "$marker" <<<"$summary"; then
    echo "review check has not yet evaluated the current capability PR body (expected body_sha256=${body_sha})"
    return 0
  fi
  return 1
}

load_manifest  # once per tick, in this shell (sensitive_verdict runs in subshells)
if [ "$manifest_state" = "ok" ] || [ "$manifest_state" = "off" ]; then
  clear_unreadable "manifest"
elif ! record_unreadable "manifest" "base"; then
  log "sensitivity manifest could not be read, and state could not be recorded ($UNREADABLE_FILE)"
  ATTENTION_RC=1
else
  manifest_tries=$(unreadable_ticks "manifest" "base")
  if [ "$manifest_tries" -ge "$UNREADABLE_TICKS" ]; then
    log "sensitivity manifest could not be read across $manifest_tries consecutive ticks; failing tick"
    ATTENTION_RC=1
  fi
fi
load_review_policy  # likewise for auth_path

# The ledger carries unevaluated PRs forward when a slot is busy. Retire old
# queue blockers even when a PR has lost its label or gone back to draft.
# Only report owner work here. updatedAt is a conservative hint of quiet,
# never evidence of abandonment, approval or the substantive adoption clock.
if [ -n "$OBSERVATIONS_TMP" ]; then
  while IFS=$'\t' read -r n reason pr; do
    [ -n "$n" ] || continue
    mark_evaluated "$n"
    case "$reason" in
      manual-draft)
        record_observation "$pr" unqueued needs_owner "$reason" "manual delivery. Check the handover and outstanding reviews." ;;
      quiet-draft)
        record_observation "$pr" unqueued needs_owner "$reason" "draft unchanged for 48h or more. Verify ownership and review before resuming." ;;
      unapproved)
        record_observation "$pr" unqueued needs_owner "$reason" "awaiting owner validation and $LABEL" ;;
    esac
  done < <(q -r --arg b "$BASE" --arg l "$LABEL" --arg r "$READY_LABEL" \
      --arg arm "$OPERATOR_ARMED_LABEL" "$OBSERVATION_LINES"'
    .[] | select(.baseRefName != $b or
                 (.autoMergeRequest == null and (labelled($r) | not)
                  and (.isDraft or (labelled($l) | not))))
    | (if .isCrossRepository != false or labelled($arm) then "clear"
       elif .isDraft and ((.body // "") | contains("Delivery mode: manual"))
            and any(plain_lines[]; . == "Delivery mode: manual")
       then "manual-draft"
       elif .baseRefName != $b then "clear"
       elif .isDraft == false then "unapproved"
       elif .isDraft and ((try (.updatedAt | fromdateiso8601) catch null) // now) <= now - 48*3600
       then "quiet-draft" else "clear" end) as $reason
    | "\(.number)\t\($reason)\t\(del(.statusCheckRollup) | tojson)"' <<<"$prs")
fi

# --- 0. declared readiness ------------------------------------------------------
# Runs first, every tick, whoever holds the slot: promoting a draft arms
# nothing. A promotion is three calls (ready, approval on, declaration off) and
# may stop between any two; the declaration label staying on is what marks it
# unfinished, and the approvals step never pins an approval while it is there.
#
# Time budget. Every declared draft costs several GitHub reads (about 10 s per
# draft through a per-command credential wrapper), and a host may kill the tick
# (the fleet coordinator allows 240 s). Steps 1-4 come after this one, so with
# a dozen declared drafts the tick used to die here, every tick, before any
# approval was pinned or anything armed: approvals then aged past
# PR_QUEUE_PIN_WINDOW_MIN unpinned and nothing merged (2026-11-28, 9 hours).
# So once the tick has run PR_QUEUE_DECLARED_DEADLINE_SEC seconds (default
# 120) this step starts no further draft and leaves the rest for the next
# tick. It always works at least one, so the reads before it can never starve
# the step outright. The draft worked longest ago goes first
# (DECLARED_TURNS_FILE records when each was last worked, and at which head).
# A new declaration has never been worked, so it leads while its pin window
# runs. So does a draft on a new head, or one GitHub reports updated since its
# turn: a renewal (the label removed and re-added) updates the PR, and the PR
# list carries that time at no extra call. A turn is recorded when the draft
# is started and again when the step moves on from it, so this step's own
# writes to the PR (a notice, a review request, a withdrawn label) fall inside
# its turn; DECLARED_TURN_SLACK_SEC (60) absorbs clock skew between this host
# and GitHub. Another actor's comment also counts as an update, which moves
# that draft forward once. Each draft worked goes to the back whatever it was
# told, so none can hold the turn and a long list is worked through over a few
# ticks.
READY_STATE_FILE="$STATE_FILE.declared"
DECLARED_TURNS_FILE="$STATE_FILE.declared-turns"
DECLARED_TURN_SLACK_SEC=60
record_turn() {  # <pr> <head>
  [ "$DRY_RUN" = "1" ] && return 0
  mkdir -p "$(dirname "$DECLARED_TURNS_FILE")" 2>/dev/null \
    && echo "$1 $2 $(date +%s)" >>"$DECLARED_TURNS_FILE" 2>/dev/null || true
}
# "<pr> <head> <epoch seconds>" per line, the last line per PR winning; an
# unreadable or missing file only means every draft looks unworked, which is fair.
# Only PRs declared right now are kept, so the file and the jq argument built
# from it stay as small as the list of declared drafts. The file is rewritten
# only when every read above succeeded, so a failed read never erases it.
turns_ok=1
declared_open=$(q -r --arg b "$BASE" --arg r "$READY_LABEL" \
  '.[] | select(.baseRefName == $b and labelled($r)) | .number' <<<"$prs" | paste -sd' ' -) \
  || { declared_open=""; turns_ok=0; }
declared_turns="{}"
if [ -e "$DECLARED_TURNS_FILE" ]; then
  if [ -r "$DECLARED_TURNS_FILE" ]; then
    declared_turns=$(awk -v keep=" $declared_open " '$1 ~ /^[0-9]+$/ && $2 ~ /^[0-9A-Za-z]+$/ && $3 ~ /^(0|[1-9][0-9]*)$/ \
        && index(keep, " " $1 " ") { h[$1] = $2; t[$1] = $3 }
      END { printf "{"; sep = ""
            for (k in t) { printf "%s\"%s\":{\"head\":\"%s\",\"at\":%s}", sep, k, h[k], t[k]; sep = "," }
            printf "}" }' \
      "$DECLARED_TURNS_FILE" 2>/dev/null) || { declared_turns="{}"; turns_ok=0; }
  else
    turns_ok=0
  fi
fi
jq -e 'type == "object"' >/dev/null 2>&1 <<<"$declared_turns" || { declared_turns="{}"; turns_ok=0; }
if [ "$DRY_RUN" != "1" ] && [ "$turns_ok" = "1" ] && [ -s "$DECLARED_TURNS_FILE" ]; then
  # One line per PR declared now; an empty object empties the file.
  jq -r 'to_entries[] | "\(.key) \(.value.head) \(.value.at)"' <<<"$declared_turns" >"$DECLARED_TURNS_FILE.tmp" 2>/dev/null \
    && mv "$DECLARED_TURNS_FILE.tmp" "$DECLARED_TURNS_FILE" 2>/dev/null || true
fi
declared=$(q -c --arg b "$BASE" --arg r "$READY_LABEL" --argjson turns "$declared_turns" \
  --argjson slack "$DECLARED_TURN_SLACK_SEC" '
  map(select(.baseRefName == $b and labelled($r)))
  | sort_by($turns[.number | tostring] as $t
            | ((.updatedAt // "") | try fromdateiso8601 catch 0) as $updated
            | if $t != null and $t.head == .headRefOid and $updated <= $t.at + $slack then $t.at else 0 end)
  | .[]' <<<"$prs") \
  || { log "could not read the declared drafts; nothing done"; exit 1; }
declared_deferred=0
declared_worked=0
turn_open=""  # "<pr> <head>" of the draft being worked, closed when the step moves on
# Reserve one full proof out of the shared tick budget for Steps 1 and 2
# whenever the tick budget fits two or more proofs, without resetting total spend.
merge_proof_spent_sec=0
if [ "$MERGE_PROOF_TICK_BUDGET_SEC" -ge $(( MERGE_PROOF_TIMEOUT_SEC * 2 )) ]; then
  merge_proof_budget_cap=$(( MERGE_PROOF_TICK_BUDGET_SEC - MERGE_PROOF_TIMEOUT_SEC ))
else
  merge_proof_budget_cap="$MERGE_PROOF_TICK_BUDGET_SEC"
fi
while read -r pr; do
  [ -n "$pr" ] || continue
  [ -z "$turn_open" ] || { record_turn $turn_open; turn_open=""; }
  n=$(jq -r .number <<<"$pr")
  if [ "$declared_worked" -gt 0 ] && [ "$SECONDS" -ge "$DECLARED_DEADLINE_SEC" ]; then
    declared_deferred=$((declared_deferred + 1))
    continue
  fi
  declared_worked=$((declared_worked + 1))
  mark_evaluated "$n"
  head=$(jq -r .headRefOid <<<"$pr")
  # Recorded at the start too, so a tick killed mid-turn still moves it back.
  record_turn "$n" "$head"
  turn_open="$n $head"
  if q -e --arg l "$LABEL" 'labelled($l)' <<<"$pr" >/dev/null; then
    # Both labels: a promotion stopped after the approval went on. If that
    # approval was pinned to the head this step validated, only the last call
    # is missing. If it was not, nothing says which head it covers, so it is
    # withdrawn and the declaration starts over on the next tick.
    at=$(latest_label_time "$n") || { log "#$n timeline unreadable; unfinished promotion left as it is"; record_observation "$pr" declared automation_broken declared-unreadable "timeline unreadable during unfinished promotion"; continue; }
    line=$(pinned "$n" "$at") || { log "#$n approval state unreadable ($STATE_FILE); unfinished promotion left as it is"; record_observation "$pr" declared automation_broken declared-unreadable "approval state unreadable during unfinished promotion"; continue; }
    hold=""
    for l in $READY_HOLD_LABELS; do
      q -e --arg l "$l" 'labelled($l)' <<<"$pr" >/dev/null && { hold="$l"; break; }
    done
    if [ -n "$hold" ]; then
      # A hold put on mid-promotion: the queue itself does not read these
      # labels, so finishing here would let it arm the PR over the hold.
      log "#$n was labelled $hold during its promotion; withdrawing $LABEL"
      act gh pr edit "$n" -R "$REPO" --remove-label "$LABEL" || log "#$n $LABEL could not be withdrawn; retried next tick"
    elif [ -n "$at" ] && [ "${line%% *}" = "$head" ] && [ "$(jq -r .isDraft <<<"$pr")" = "false" ]; then
      # Pinned to this very head, on a PR already marked ready: that is this
      # step's own promotion. An older approval left on a PR that was then
      # pushed to, sent back to draft and declared again is not, and falls
      # through to be withdrawn.
      log "#$n finishing its promotion: removing $READY_LABEL"
      act gh pr edit "$n" -R "$REPO" --remove-label "$READY_LABEL" || log "#$n $READY_LABEL could not be removed; retried next tick"
    else
      log "#$n carries $LABEL with no pin on ${head:0:8} from this promotion; withdrawing it"
      act gh pr edit "$n" -R "$REPO" --remove-label "$LABEL" || log "#$n $LABEL could not be withdrawn; retried next tick"
    fi
    continue
  fi
  if held_by=$(operator_only "$pr"); then
    log "#$n declared ready but is $held_by; the operator readies and merges it by hand; skipped"
    notify "$n" declared-operator-only "$head" "not promoted: this PR is $held_by, so \`$READY_LABEL\` does not apply to it and the operator handles it by hand."
    record_observation "$pr" declared needs_owner declared-operator-only "not promoted: $held_by (operator handles by hand)"
    continue
  fi
  # Delegation does not reach this route. A sensitive diff enters the queue
  # only when its owner, present to see validation pass, marks it ready and
  # applies the approval; an advance declaration is never promoted into it.
  if verdict=$(sensitive_verdict "$pr"); then
    class="${verdict%%$'\t'*}"
    why="${verdict#*$'\t'}"
    if [ "$class" = "unreadable-manifest" ]; then
      log "#$n declared ready, but $why; declaration skipped this tick"
      record_observation "$pr" declared automation_broken declared-unreadable "not promoted: $why"
      continue
    fi
    if [ "$class" = "unreadable-diff" ]; then
      if ! record_unreadable "declared-$n" "$head"; then
        log "#$n declared ready, $why, and state could not be recorded ($UNREADABLE_FILE); declaration skipped this tick"
        record_observation "$pr" declared automation_broken declared-unreadable "not promoted: $why"
        continue
      fi
      tries=$(unreadable_ticks "declared-$n" "$head")
      if [ "$tries" -ge "$UNREADABLE_TICKS" ]; then
        log "#$n declared ready, but $why ($tries times on ${head:0:8}); skipped"
        notify "$n" declared-unreadable "$head" "not promoted: $why across $tries checks, so governance sensitivity could not be verified and \`$READY_LABEL\` cannot promote this head automatically. Its owner marks it ready and applies \`$LABEL\` once validation has passed, or merges by hand (docs/dev/GOVERNANCE_SENSITIVITY.md)."
        record_observation "$pr" declared automation_broken declared-unreadable "not promoted: $why across $tries checks"
      else
        log "#$n declared ready, but $why ($tries of $UNREADABLE_TICKS on ${head:0:8}); declaration skipped this tick"
      fi
      continue
    fi
    clear_unreadable "declared-$n"
    log "#$n declared ready but touches a governance-sensitive surface ($why); skipped"
    notify "$n" declared-sensitive "$head" "not promoted: this diff touches a governance-sensitive surface (\`$why\`), so \`$READY_LABEL\` does not apply to it. Its owner marks it ready and applies \`$LABEL\` once validation has passed (docs/dev/GOVERNANCE_SENSITIVITY.md)."
    record_observation "$pr" declared needs_owner declared-sensitive "not promoted: governance-sensitive surface ($why); owner marks ready + applies $LABEL"
    continue
  fi
  clear_unreadable "declared-$n"
  hold=""
  for l in $READY_HOLD_LABELS; do
    q -e --arg l "$l" 'labelled($l)' <<<"$pr" >/dev/null && { hold="$l"; break; }
  done
  if [ -n "$hold" ]; then
    log "#$n declared ready but labelled $hold; skipped"
    record_observation "$pr" declared needs_owner declared-held "not promoted: explicit hold label $hold"
    continue
  fi
  # Every declared draft must state a single classification (`fix` or
  # `capability`, operator ruling 2026-11-21); an unclassified body or one
  # stating both is skipped. `review` enforces two independent model families
  # on all `capability` PRs, and `ready-when-validated` auto-promotion stays
  # restricted to `second_family_paths` drafts (owners mark unlisted capability
  # drafts ready directly once both families and CI pass).
  declared_class=$(jq -r '[(.body // "") | match("\\b(?:classification|class)\\s*:\\s*[*` ]*(fix|capability)\\b"; "gi")
                           | .captures[0].string | ascii_downcase]
                          | unique | if length == 1 then .[0] else "" end' <<<"$pr")
  if [ -z "$declared_class" ]; then
    log "#$n declared ready without a single Classification: fix or capability in its body; skipped"
    notify "$n" declared-unclassified "$head" "not promoted: \`$READY_LABEL\` requires the PR body to state \`Classification: fix\` or \`Classification: capability\` (with no conflicting classification)."
    record_observation "$pr" declared needs_owner declared-unclassified "not promoted: body missing single Classification: fix or capability"
    continue
  fi
  if [ "$declared_class" = "capability" ]; then
    if [ "$auth_state" != "ok" ] || ! auth_path "$head" >/dev/null; then
      log "#$n declared ready as Classification: capability outside two-family review paths; skipped"
      notify "$n" declared-capability-unlisted "$head" "not promoted: \`$READY_LABEL\` auto-promotes a \`Classification: capability\` draft only when its diff touches a \`scripts/dev/review_policy.json\` \`second_family_paths\` file. On unlisted capability PRs, \`review\` still enforces two independent model families; mark the PR ready and apply \`$LABEL\` directly once both families and CI pass."
      record_observation "$pr" declared needs_owner declared-capability-unlisted "not promoted: Classification: capability outside second_family_paths; needs two families then manual ready + $LABEL"
      continue
    fi
  fi
  times=$(LABEL="$READY_LABEL" approval_times "$n") || { log "#$n timeline unreadable; declaration skipped"; record_observation "$pr" declared automation_broken declared-unreadable "timeline unreadable"; continue; }
  declared_at=$(grep '^L ' <<<"$times" | cut -d' ' -f2 | sort | tail -1)
  pushed_at=$(grep '^C ' <<<"$times" | cut -d' ' -f2 | sort | tail -1)
  declared_last_act=$({ grep '^A ' <<<"$times" || true; } | cut -d' ' -f2 | sort | tail -1)
  [ -n "$declared_at" ] || { log "#$n has no readable $READY_LABEL event; skipped"; record_observation "$pr" declared automation_broken declared-unreadable "no readable $READY_LABEL event" "$declared_last_act"; continue; }
  pinned_line=$(STATE_FILE="$READY_STATE_FILE" pinned "$n" "$declared_at") \
    || { log "#$n declaration state unreadable ($READY_STATE_FILE); skipped"; record_observation "$pr" declared automation_broken declared-unreadable "declaration state unreadable" "$declared_last_act"; continue; }
  verified_clean_merge=0
  if [ -n "$pushed_at" ] && [[ "$pushed_at" > "$declared_at" ]]; then
    stale_ok=0
    if [ -n "$pinned_line" ]; then
      read -r pinned_sha pinned_fp pinned_prov <<<"$pinned_line"
      if [ "$pinned_sha" = "$head" ] && [ "$pinned_prov" = "clean_merge" ]; then
        stale_ok=1
      elif [ "$pinned_sha" != "$head" ]; then
        if merge_proof_locked_out "declared-merge-proof-$n" "$pr" declared "$n" "$head" "$pinned_sha" "$READY_LABEL" declared-merge-proof-unreadable "$declared_last_act"; then
          continue
        fi
        proof_rc=0
        clean_base_merge_proof "$pinned_sha" "$head" || proof_rc=$?
        if [ "$proof_rc" -eq 0 ]; then
          clear_unreadable "declared-merge-proof-$n"
          stale_ok=1
          verified_clean_merge=1
        elif [ "$proof_rc" -eq 2 ]; then
          handle_unreadable_merge_proof "declared-merge-proof-$n" "$pr" declared "$n" "$head" "$pinned_sha" "$READY_LABEL" declared-merge-proof-unreadable "$declared_last_act"
          continue
        fi
      fi
    fi
    if [ "$stale_ok" -ne 1 ]; then
      log "#$n has a commit from $pushed_at, after its declaration at $declared_at; remove and re-add $READY_LABEL to declare it"
      notify "$n" declared-stale-push "$head" "not promoted: a commit from $pushed_at came after the \`$READY_LABEL\` label ($declared_at), so the declaration no longer covers this head. To declare this head, remove the label, then add it (AGENTS.md says who may)."
      record_observation "$pr" declared needs_owner declared-stale-push "not promoted: commit after $READY_LABEL ($declared_at); renew label" "$declared_last_act"
      continue
    fi
  fi
  if [ -z "$pinned_line" ]; then
    age=$(minutes_since "$declared_at")
    late_rc=1
    if [ "$age" -gt "$PIN_WINDOW_MIN" ]; then
      late_rc=0
      late_pin_proof "$pr" "$n" "$declared_at" "$age" "$times" || late_rc=$?
      if [ "$late_rc" -eq 2 ]; then
        log "#$n review runs on ${head:0:8} unreadable; cannot tell whether its declaration can be pinned late; retried next tick"
        record_observation "$pr" declared automation_broken declared-unreadable "review runs unreadable for late pin" "$declared_last_act"
        continue
      fi
      [ "$late_rc" -ne 0 ] || log "#$n declaration at $declared_at first seen ${age}m late; ${head:0:8} was its head before then and has not moved; pinning it"
    fi
    if [ "$age" -gt "$PIN_WINDOW_MIN" ] && [ "$late_rc" -ne 0 ]; then
      log "#$n declaration at $declared_at was never pinned and is ${age}m old; remove and re-add $READY_LABEL"
      notify "$n" declared-unpinned "$head" "not promoted: the \`$READY_LABEL\` label went on at $declared_at, more than ${PIN_WINDOW_MIN} minutes before the queue saw it, so it no longer says which head was declared. It needs renewing: remove the label, then add it (AGENTS.md says who may)."
      record_observation "$pr" declared needs_owner declared-unpinned "not promoted: $READY_LABEL unpinned after ${PIN_WINDOW_MIN}m; renew label" "$declared_last_act"
      continue
    fi
    fp=$(fingerprint "$head") || { log "#$n diff unreadable; cannot record what was declared; skipped"; record_observation "$pr" declared automation_broken declared-unreadable "diff unreadable for pin" "$declared_last_act"; continue; }
    STATE_FILE="$READY_STATE_FILE" pin "$n" "$head" "$declared_at" "$fp" \
      || { log "#$n could not record its declaration; skipped"; continue; }
    declared_fp="$fp"
  else
    read -r pinned_sha pinned_fp pinned_prov <<<"$pinned_line"
    declared_fp="$pinned_fp"
    if [ "$pinned_sha" != "$head" ]; then
      fp=$(fingerprint "$head") || { log "#$n diff unreadable; declaration skipped"; record_observation "$pr" declared automation_broken declared-unreadable "diff unreadable for pin verify" "$declared_last_act"; continue; }
      if [ "$fp" != "$pinned_fp" ]; then
        if [ "$verified_clean_merge" -eq 1 ]; then
          log "#$n clean base merge from ${pinned_sha:0:8} to ${head:0:8} verified; carrying declaration forward"
        else
          if merge_proof_locked_out "declared-merge-proof-$n" "$pr" declared "$n" "$head" "$pinned_sha" "$READY_LABEL" declared-merge-proof-unreadable "$declared_last_act"; then
            continue
          fi
          proof_rc=0
          clean_base_merge_proof "$pinned_sha" "$head" || proof_rc=$?
          if [ "$proof_rc" -eq 0 ]; then
            clear_unreadable "declared-merge-proof-$n"
            verified_clean_merge=1
            log "#$n clean base merge from ${pinned_sha:0:8} to ${head:0:8} verified; carrying declaration forward"
          elif [ "$proof_rc" -eq 2 ]; then
            handle_unreadable_merge_proof "declared-merge-proof-$n" "$pr" declared "$n" "$head" "$pinned_sha" "$READY_LABEL" declared-merge-proof-unreadable "$declared_last_act"
            continue
          else
            log "#$n changed since its declaration at ${pinned_sha:0:8}; remove and re-add $READY_LABEL to declare ${head:0:8}"
            notify "$n" declared-changed "$head" "not promoted: the change differs from what was declared at \`${pinned_sha:0:8}\` (more than a base update). To declare \`${head:0:8}\`, remove the \`$READY_LABEL\` label, then add it (AGENTS.md says who may)."
            record_observation "$pr" declared needs_owner declared-changed "not promoted: diff changed since declaration at ${pinned_sha:0:8}; renew $READY_LABEL" "$declared_last_act"
            continue
          fi
        fi
      fi
      if [ "$verified_clean_merge" -eq 1 ]; then
        STATE_FILE="$READY_STATE_FILE" pin "$n" "$head" "$declared_at" "$fp" clean_merge \
          || { log "#$n could not record its carried declaration; skipped"; continue; }
      else
        STATE_FILE="$READY_STATE_FILE" pin "$n" "$head" "$declared_at" "$fp" \
          || { log "#$n could not record its declaration update; skipped"; continue; }
      fi
      declared_fp="$fp"
    fi
  fi

  # What only the author can clear is said first, so it is not hidden
  # behind a review that has yet to come back.
  case "$(jq -r .mergeable <<<"$pr")" in
    MERGEABLE) ;;
    CONFLICTING)
      log "#$n declared ready but CONFLICTING; skipped"
      notify "$n" declared-conflicting "$head" "not promoted: this PR conflicts with master. Merge master in, then renew the declaration (remove the \`$READY_LABEL\` label, then add it)."
      record_observation "$pr" declared needs_owner declared-conflicting "not promoted: conflicts with $BASE; merge $BASE and renew $READY_LABEL" "$declared_last_act"
      continue ;;
    *) continue ;;  # GitHub is still computing mergeability
  esac

  others='[rollup[] | select((.name // .context) != "review")] as $o | {statusCheckRollup: $o}'
  if [ "$(q "$others | failed | length" <<<"$pr")" -gt 0 ]; then
    # Before the infra lane, as in the queue: failures the base shares are the
    # base's. While its other checks still run, wait to see whether it fails
    # anything of its own.
    if base_explains_failures "$pr" "$others"; then
      [ "$(q "$others | pending | length" <<<"$pr")" -eq 0 ] || continue
      failed_names=$(base_failure_names "$pr" "$others")
      log "#$n declared ready; $failed_names also failing on $BASE at ${tick_base_sha:0:8}; waiting for $BASE"
      notify "$n" declared-base-red "$head" "not promoted yet: $failed_names also fail on \`$BASE\` at \`${tick_base_sha:0:12}\`, so the queue cannot tell whether these failures are this PR's. Once \`$BASE\` is green, update the branch; a failure of its own shows then."
      record_observation "$pr" declared automation_broken base-red "waiting: $failed_names also failing on $BASE" "$declared_last_act"
      continue
    fi
    if base_pending_explains_failures "$pr" "$others"; then
      [ "$(q "$others | pending | length" <<<"$pr")" -eq 0 ] || continue
      failed_names=$(base_failure_names "$pr" "$others")
      log "#$n declared ready; $failed_names still pending on $BASE at ${tick_base_sha:0:8}; waiting for $BASE"
      record_observation "$pr" declared automation_broken base-pending "waiting: $failed_names still pending on $BASE" "$declared_last_act"
      continue
    fi
    if [ "$INFRA_RETRY_MAX" -gt 0 ] \
       && [ "$(q "$others | pending | length" <<<"$pr")" -eq 0 ] \
       && infra_run=$(macos_runner_candidate_run "$(q -c "$others" <<<"$pr")"); then
      infra_rc=0
      infra_failed_epoch=$(classify_infra_failure "$infra_run" "$head") || infra_rc=$?
      case "$infra_failed_epoch" in ''|*[!0-9]*) infra_failed_epoch=0 ;; esac
      if [ "$infra_rc" -eq 2 ]; then
        clear_unreadable "declared-infra-$n"
        log "#$n declared ready; unassigned-runner retry already in progress or in CI grace on run $infra_run; waiting"
        continue
      elif [ "$infra_rc" -ge 3 ]; then
        if ! record_unreadable "declared-infra-$n" "$head"; then
          log "#$n declared ready; unassigned-runner classification unreadable on run $infra_run, and state could not be recorded ($UNREADABLE_FILE); deferring"
          record_observation "$pr" declared automation_broken declared-unreadable "unassigned-runner classification temporarily unreadable" "$declared_last_act"
          continue
        fi
        tries=$(unreadable_ticks "declared-infra-$n" "$head")
        if [ "$tries" -ge "$UNREADABLE_TICKS" ]; then
          log "#$n declared ready; unassigned-runner classification unreadable on run $infra_run across $tries ticks; skipped"
          notify "$n" declared-infra-unreadable "$head" "not promoted: \`macos platform tests\` failure on run \`$infra_run\` could not be classified across $tries consecutive checks. Re-run the workflow or check CI manually."
          record_observation "$pr" declared automation_broken declared-unreadable "unassigned-runner classification unreadable across $tries checks" "$declared_last_act"
        else
          log "#$n declared ready; unassigned-runner classification temporarily unreadable on run $infra_run ($tries of $UNREADABLE_TICKS); deferring"
          record_observation "$pr" declared automation_broken declared-unreadable "unassigned-runner classification temporarily unreadable ($tries/$UNREADABLE_TICKS)" "$declared_last_act"
        fi
        continue
      elif [ "$infra_rc" -eq 0 ]; then
        clear_unreadable "declared-infra-$n"
        if ! infra_state=$(infra_retry_state "$n" "$declared_at"); then
          log "#$n declared ready; infra retry state unreadable ($INFRA_RETRIES_FILE); skipping retry"
          record_observation "$pr" declared automation_broken declared-unreadable "infra retry state unreadable" "$declared_last_act"
          continue
        fi
        read -r infra_attempts infra_next_at <<<"$infra_state"
        now_epoch=$(date -u +%s)
        if [ "$infra_attempts" -ge "$INFRA_RETRY_MAX" ]; then
          log "#$n declared ready; macOS runner starvation exhausted ($infra_attempts/$INFRA_RETRY_MAX) on run $infra_run; skipped"
          notify "$n" declared-infra-exhausted "$head" "not promoted: \`macos platform tests\` exhausted $infra_attempts automatic macOS runner recovery attempt(s) (repeated runner unavailability or refused re-runs). Re-run the workflow once runners recover, or remove and re-add \`$READY_LABEL\` to reset retries."
          record_observation "$pr" declared automation_broken declared-infra-exhausted "not promoted: macos platform tests exhausted $infra_attempts automatic recovery attempts" "$declared_last_act"
          continue
        fi
        next_attempts=$((infra_attempts + 1))
        wait_until="$infra_next_at"
        if [ "$infra_failed_epoch" -gt 0 ]; then
          cool_until=$(( infra_failed_epoch + $(infra_backoff_seconds "$next_attempts") ))
          [ "$cool_until" -gt "$wait_until" ] && wait_until="$cool_until"
        fi
        if [ "$now_epoch" -lt "$wait_until" ]; then
          rem_min=$(( (wait_until - now_epoch + 59) / 60 ))
          log "#$n declared ready; macOS runner starvation on run $infra_run; backoff ${rem_min}m remaining (retry $next_attempts of $INFRA_RETRY_MAX)"
          continue
        fi
        next_at=$(( now_epoch + $(infra_backoff_seconds $((next_attempts + 1))) ))
        # Persist first: if state cannot be recorded, re-running would repeat forever.
        if ! record_infra_retry "$n" "$declared_at" "$next_attempts" "$next_at"; then
          log "#$n declared ready; could not record infra retry state ($INFRA_RETRIES_FILE); not re-running"
          record_observation "$pr" declared automation_broken declared-unreadable "could not persist infra retry state" "$declared_last_act"
          continue
        fi
        if infra_out=$(act gh run rerun "$infra_run" --failed -R "$REPO" 2>&1); then
          [ -n "$infra_out" ] && echo "$infra_out"
          log "#$n declared ready; macOS runner starvation on run $infra_run; started infra retry $next_attempts of $INFRA_RETRY_MAX"
        elif grep -qiE "already running|already in progress|status is (in_progress|queued|waiting|pending|requested)" <<<"$infra_out"; then
          record_infra_retry "$n" "$declared_at" "$infra_attempts" "$infra_next_at" || true
          log "#$n declared ready; run $infra_run already in progress; waiting without burning infra retry"
        else
          log "#$n declared ready; infra rerun of $infra_run refused (counted as attempt $next_attempts of $INFRA_RETRY_MAX): $(tr '\n' ' ' <<<"$infra_out" | cut -c1-300)"
        fi
        continue
      else
        clear_unreadable "declared-infra-$n"
      fi
    fi
    failed_names=$(q -r "$others | failed | map(.name // .context) | unique | join(\", \")" <<<"$pr")
    log "#$n declared ready but checks failed on ${head:0:8}; skipped"
    notify "$n" declared-failing "$head" "not promoted: $failed_names failed on this head. Fix it, then renew the declaration (remove the \`$READY_LABEL\` label, then add it)."
    record_observation "$pr" declared needs_owner declared-failing "not promoted: failing checks ($failed_names); fix and renew $READY_LABEL" "$declared_last_act"
    continue
  fi

  # Review first: findings park the `review` check as ACTION_REQUIRED, and
  # that is the author's to fix or dispose, not a check awaiting approval.
  unmet=$(REQUIRED_CHECKS="$REQUIRED_CHECKS review" unmet_required_checks "$pr")
  if [ -n "$unmet" ]; then
    log "#$n declared ready, waiting on $unmet"
    case " $unmet" in
      *review=ACTION_REQUIRED*)
        notify "$n" declared-review "$head" "not promoted: the \`review\` check needs action on this head (open findings, or a required model family still missing). Fix or dispose the findings; a push needs the declaration renewed (remove the \`$READY_LABEL\` label, then add it)."
        record_observation "$pr" declared needs_owner declared-review "not promoted: review=ACTION_REQUIRED (open findings or missing required family)" "$declared_last_act"
        # A missing second family reads as ACTION_REQUIRED too, and the shared
        # sweep supplies it to a draft only on request. Wait for fast preflight
        # checks (such as `smoke`) before spending a shared-host review slot.
        if ! q -e --arg a "$REVIEW_REQUEST_LABEL" --arg h "$REVIEW_HOLD_LABEL" 'labelled($a) or labelled($h)' <<<"$pr" >/dev/null; then
          if preflight_unmet=$(unmet_review_preflight_checks "$pr") && [ -n "$preflight_unmet" ]; then
            log "#$n declared ready; deferring $REVIEW_REQUEST_LABEL until preflight passes ($preflight_unmet)"
          else
            log "#$n declared ready; requesting the review it still needs"
            act gh pr edit "$n" -R "$REPO" --add-label "$REVIEW_REQUEST_LABEL" \
              || log "#$n could not be labelled $REVIEW_REQUEST_LABEL; retried next tick"
          fi
        fi ;;
      *review=*)
        # Not reviewed yet. A draft is reviewed by the shared sweep only on
        # request, so the declaration carries the request: added once, and
        # only while there is no passing review to wait for and fast preflight
        # checks (such as `smoke`) have passed.
        if q -e --arg h "$REVIEW_HOLD_LABEL" 'labelled($h)' <<<"$pr" >/dev/null; then
          log "#$n declared ready but labelled $REVIEW_HOLD_LABEL; no review is requested for it"
          notify "$n" declared-review-held "$head" "waiting: this PR carries both \`$READY_LABEL\` and \`$REVIEW_HOLD_LABEL\`. It is promoted only once its \`review\` check passes, and the hold stops the shared host reviewing it; remove one of the two, or record a review yourself."
          record_observation "$pr" declared needs_owner declared-review-held "waiting: carries both $READY_LABEL and $REVIEW_HOLD_LABEL" "$declared_last_act"
        elif ! q -e --arg a "$REVIEW_REQUEST_LABEL" 'labelled($a)' <<<"$pr" >/dev/null; then
          if preflight_unmet=$(unmet_review_preflight_checks "$pr") && [ -n "$preflight_unmet" ]; then
            log "#$n declared ready; deferring $REVIEW_REQUEST_LABEL until preflight passes ($preflight_unmet)"
          else
            log "#$n declared ready; requesting its review"
            act gh pr edit "$n" -R "$REPO" --add-label "$REVIEW_REQUEST_LABEL" \
              || log "#$n could not be labelled $REVIEW_REQUEST_LABEL; retried next tick"
          fi
        fi ;;
    esac
    continue
  fi
  if [ "$declared_class" = "capability" ] && waived=$(review_waived "$n" "$head"); then
    log "#$n declared ready as Classification: capability, but $waived; skipped"
    notify "$n" declared-capability-waived "$head" "not promoted: this \`Classification: capability\` draft requires two reviewing model families, and $waived."
    record_observation "$pr" declared needs_owner declared-capability-waived "not promoted: Classification: capability requires two reviewing families ($waived)" "$declared_last_act"
    continue
  fi

  if [ "$(q "$others | pending | length" <<<"$pr")" -gt 0 ]; then
    continue  # CI still running on this head
  fi
  if [ "$(q "$others | parked | length" <<<"$pr")" -gt 0 ]; then
    parked_other=$(q -r "$others | parked_check_names" <<<"$pr")
    log "#$n declared ready but requires action on $parked_other (ACTION_REQUIRED); skipped"
    record_observation "$pr" declared needs_owner declared-parked "not promoted: ACTION_REQUIRED on $parked_other" "$declared_last_act"
    continue
  fi
  # Nothing failing is not the same as something passing: a head whose CI has
  # not reported yet has an empty rollup.
  if [ "$(q "$others | [rollup[] | select((.conclusion // .state // \"\") == \"SUCCESS\")] | length" <<<"$pr")" -eq 0 ]; then
    continue
  fi

  # The tick's snapshot is minutes old. Promote only the head it validated,
  # and only while the declaration still stands.
  live=$(gh pr view "$n" -R "$REPO" --json headRefOid,labels 2>/dev/null) \
    || { log "#$n could not be re-read; not promoted this tick"; continue; }
  if [ "$(jq -r .headRefOid <<<"$live")" != "$head" ] \
     || ! jq -e --arg r "$READY_LABEL" 'any(.labels[]?; .name == $r)' <<<"$live" >/dev/null; then
    log "#$n moved or lost $READY_LABEL since this tick began; not promoted"
    continue
  fi
  # A hold added since the snapshot counts too: once promoted, the queue
  # would arm the PR without looking at these labels again.
  hold=""
  for l in $READY_HOLD_LABELS $OPERATOR_ONLY_LABELS $OPERATOR_ARMED_LABEL; do
    jq -e --arg l "$l" 'any(.labels[]?; .name == $l)' <<<"$live" >/dev/null && { hold="$l"; break; }
  done
  if [ -n "$hold" ]; then
    log "#$n was labelled $hold since this tick began; not promoted"
    continue
  fi

  log "#$n validated as declared at ${head:0:8}; marking ready and queueing"
  if [ "$(jq -r .isDraft <<<"$pr")" = "true" ]; then
    act gh pr ready "$n" -R "$REPO" || { log "#$n could not be marked ready; retried next tick"; continue; }
  fi
  # Ready first: a draft carrying the approval is outside the queue.
  act gh pr edit "$n" -R "$REPO" --add-label "$LABEL" \
    || { log "#$n marked ready but could not be labelled $LABEL; retried next tick"; continue; }
  [ "$DRY_RUN" = "1" ] && { act gh pr edit "$n" -R "$REPO" --remove-label "$READY_LABEL"; continue; }
  # Pin the approval to the head this step validated, now, and fail closed.
  # Left to the approvals step of a later tick, the pin would take whatever
  # head is there by then: a push between the two ticks can carry a commit
  # date before the label, and review is only advisory once a PR is queued.
  # So the declaration label comes off only after the pin is written, and an
  # approval that cannot be pinned is withdrawn; the declaration then stands
  # and the next tick promotes it again.
  if at=$(latest_label_time "$n") && [ -n "$at" ] && pin "$n" "$head" "$at" "$declared_fp"; then
    clear_infra_retries "$n" || true
    act gh pr edit "$n" -R "$REPO" --remove-label "$READY_LABEL" \
      || log "#$n queued; $READY_LABEL could not be removed and is retried next tick"
  else
    log "#$n: its approval could not be pinned to ${head:0:8}; withdrawing it until the next tick"
    act gh pr edit "$n" -R "$REPO" --remove-label "$LABEL" \
      || log "#$n $LABEL could not be withdrawn; the next tick withdraws it"
  fi
done <<<"$declared"
[ -z "$turn_open" ] || record_turn $turn_open
[ "$declared_deferred" -eq 0 ] \
  || log "$declared_deferred declared draft(s) left for the next tick: ${SECONDS}s in, past PR_QUEUE_DECLARED_DEADLINE_SEC=$DECLARED_DEADLINE_SEC, so the approved PRs keep their time"

# Unlock the reserved proof budget for Steps 1 and 2 while keeping total
# Step 0 + Steps 1-2 proof spend bounded by MERGE_PROOF_TICK_BUDGET_SEC
# (clamping any 1s timer overshoot from Step 0 so the reserved proof still fits).
if [ "$MERGE_PROOF_TICK_BUDGET_SEC" -ge $(( MERGE_PROOF_TIMEOUT_SEC * 2 )) ] \
   && [ "$merge_proof_spent_sec" -gt $(( MERGE_PROOF_TICK_BUDGET_SEC - MERGE_PROOF_TIMEOUT_SEC )) ]; then
  merge_proof_spent_sec=$(( MERGE_PROOF_TICK_BUDGET_SEC - MERGE_PROOF_TIMEOUT_SEC ))
fi
merge_proof_budget_cap="$MERGE_PROOF_TICK_BUDGET_SEC"

# --- 1. tidy the slot -----------------------------------------------------------
# Arms this script made: "<pr> <armed-at> <subject-key>" per line. An armed PR
# is the script's when GitHub's arming time matches a recorded one. Only those
# are ever disarmed; a PR the maintainer armed by hand (labelled or not, or
# re-armed later, which carries a later time) is left alone. The subject key
# makes a title or signature edit refresh the stored auto-merge message
# instead of landing the value that was current when the PR was first armed.
ARMS_FILE="$STATE_FILE.arms"
record_arm() {  # <pr> <subject> <signature>
  local key
  [ "$DRY_RUN" = "1" ] && return 0
  key=$(subject_key "$2" "$3") || return 1
  mkdir -p "$(dirname "$ARMS_FILE")" && echo "$1 $(date -u +%FT%TZ) $key" >>"$ARMS_FILE"
}
recorded_subject_key() {  # <pr>
  [ -f "$ARMS_FILE" ] || return 1
  awk -v n="$1" '$1 == n { k = $3 } END { if (k) print k }' "$ARMS_FILE"
}
arm_subject_issue() {  # <pr> <pr-json> -> legacy_signed or changed; fails when current
  local recorded subject current
  recorded=$(recorded_subject_key "$1")
  subject=$(squash_subject "$2")
  current=$(subject_key "$subject" "$(squash_signature "$2")")
  if [ -z "$recorded" ]; then
    # Pre-upgrade arms have no key. GitHub's default subject is still correct
    # for an unsigned PR; only a signed PR needs one deliberate refresh so its
    # model token reaches Git history.
    [ -n "$subject" ] && echo "legacy_signed"
  elif [ "$recorded" != "$current" ]; then
    echo "changed"
  else
    return 1
  fi
}
# Re-runs GitHub refused to start: "<pr> <head-sha>" per refused tick.
RERUNS_FILE="$STATE_FILE.reruns"
RETRIED_HEADS_FILE="$STATE_FILE.retried"
record_retried_head() {  # <pr> <head>
  local tmp
  [ "$DRY_RUN" = "1" ] && return 0
  mkdir -p "$(dirname "$RETRIED_HEADS_FILE")" || return 1
  tmp="$RETRIED_HEADS_FILE.tmp.$$"
  { [ ! -f "$RETRIED_HEADS_FILE" ] || awk -v n="$1" '$1 != n' "$RETRIED_HEADS_FILE"; echo "$1 $2"; } >"$tmp" \
    && mv "$tmp" "$RETRIED_HEADS_FILE"
}
retried_head() {  # <pr> -> head-sha recorded when merge-retried was applied, or empty
  [ -f "$RETRIED_HEADS_FILE" ] || return 0
  awk -v n="$1" '$1 == n { h = $2 } END { if (h != "") print h }' "$RETRIED_HEADS_FILE"
}
clear_retried_head() {  # <pr>
  local tmp
  [ "$DRY_RUN" = "1" ] && return 0
  [ -f "$RETRIED_HEADS_FILE" ] || return 0
  tmp="$RETRIED_HEADS_FILE.tmp.$$"
  awk -v n="$1" '$1 != n' "$RETRIED_HEADS_FILE" >"$tmp" && mv "$tmp" "$RETRIED_HEADS_FILE"
}
record_refused_rerun() {  # <pr> <head>
  [ "$DRY_RUN" = "1" ] && return 0
  mkdir -p "$(dirname "$RERUNS_FILE")" && echo "$1 $2" >>"$RERUNS_FILE"
}
refused_reruns() {  # <pr> <head> -> count
  [ -f "$RERUNS_FILE" ] || { echo 0; return 0; }
  awk -v n="$1" -v h="$2" '$1 == n && $2 == h { c++ } END { print c + 0 }' "$RERUNS_FILE"
}
# Arms refused before any call reached GitHub: "<pr> <head-sha>" per refused
# tick. PR_QUEUE_ARM_REFUSAL_EXIT names the exit status a `gh` wrapper returns
# when its own pre-arm checks refuse the arm; unset (the default), every failed
# arm is treated as before. While a head has fewer than
# PR_QUEUE_ARM_REFUSAL_TICKS refusals on one commit it keeps its place and the
# tick stops, since the usual cause is a check still running. From then on the
# arm is still tried every tick, but a refusal no longer stops the tick: the
# next PR is considered, with a notice on the refused one. One stale check on
# a head held nine labelled PRs for 31 hours on 2026-11-26. An arm that goes
# through, an ordinary failed arm, or a new head clears the count.
ARM_REFUSAL_EXIT="${PR_QUEUE_ARM_REFUSAL_EXIT:-}"
ARM_REFUSAL_TICKS="${PR_QUEUE_ARM_REFUSAL_TICKS:-12}"
ARM_REFUSALS_FILE="$STATE_FILE.arm-refusals"
record_refused_arm() {  # <pr> <head>
  [ "$DRY_RUN" = "1" ] && return 0
  mkdir -p "$(dirname "$ARM_REFUSALS_FILE")" && echo "$1 $2" >>"$ARM_REFUSALS_FILE"
}
refused_arms() {  # <pr> <head> -> count (0 when the record cannot be read)
  local c
  [ -f "$ARM_REFUSALS_FILE" ] || { echo 0; return 0; }
  c=$(awk -v n="$1" -v h="$2" '$1 == n && $2 == h { c++ } END { print c + 0 }' "$ARM_REFUSALS_FILE" 2>/dev/null) || c=""
  case "$c" in ''|*[!0-9]*) echo 0 ;; *) echo "$c" ;; esac
}
clear_refused_arms() {  # <pr>
  [ "$DRY_RUN" = "1" ] && return 0
  [ -f "$ARM_REFUSALS_FILE" ] || return 0
  awk -v n="$1" '$1 != n' "$ARM_REFUSALS_FILE" >"$ARM_REFUSALS_FILE.tmp" && mv "$ARM_REFUSALS_FILE.tmp" "$ARM_REFUSALS_FILE"
}
# Arms that failed when reaching GitHub (e.g. a ruleset or unresolved-thread
# block in a repository with auto-merge disabled): "<pr> <head-sha>" per failed
# tick. Kept separate from ARM_REFUSALS_FILE so an ordinary arm failure still
# clears wrapper refusals, and still stops the tick while under
# PR_QUEUE_ARM_FAILURE_TICKS in case a single failure left GitHub armed on a
# timeout. Once the same head has failed that many ticks (with each tick's
# Step 1 confirming it remained unarmed), the queue posts one notice naming
# GitHub's reported block and considers later PRs.
ARM_FAILURE_TICKS="${PR_QUEUE_ARM_FAILURE_TICKS:-$ARM_REFUSAL_TICKS}"
case "$ARM_FAILURE_TICKS" in
  ''|0|1|0?*|*[!0-9]*) log "PR_QUEUE_ARM_FAILURE_TICKS must be a whole number >= 2; nothing done"; exit 1 ;;
esac
ARM_FAILURES_FILE="$STATE_FILE.arm-failures"
record_failed_arm() {  # <pr> <head>
  [ "$DRY_RUN" = "1" ] && return 0
  { [ ! -e "$ARM_FAILURES_FILE" ] || [ -r "$ARM_FAILURES_FILE" ]; } || return 1
  mkdir -p "$(dirname "$ARM_FAILURES_FILE")" && echo "$1 $2" >>"$ARM_FAILURES_FILE"
}
failed_arms() {  # <pr> <head> -> count (0 when the record cannot be read)
  local c
  [ -f "$ARM_FAILURES_FILE" ] || { echo 0; return 0; }
  c=$(awk -v n="$1" -v h="$2" '$1 == n && $2 == h { c++ } END { print c + 0 }' "$ARM_FAILURES_FILE" 2>/dev/null) || c=""
  case "$c" in ''|*[!0-9]*) echo 0 ;; *) echo "$c" ;; esac
}
clear_failed_arms() {  # <pr>
  local tmp
  [ "$DRY_RUN" = "1" ] && return 0
  [ -f "$ARM_FAILURES_FILE" ] || return 0
  tmp="$ARM_FAILURES_FILE.tmp.$$"
  if awk -v n="$1" '$1 != n' "$ARM_FAILURES_FILE" >"$tmp"; then
    mv "$tmp" "$ARM_FAILURES_FILE" || { rm -f "$tmp"; return 1; }
  else
    rm -f "$tmp"
    return 1
  fi
}
# A refusal is not always a check that is late or stuck: a required check may
# never have started on the head at all — for example, `Analyze (...)` when a
# branch predates the repository's CodeQL workflow or its `pull_request`
# trigger did not run on that head, so re-running a job cannot help. From the
# PR_QUEUE_ARM_ABSENT_CHECK_NOTICE_TICKS-th refusal on a head
# (default 3), the queue looks for required checks with no run and no status
# on it and, if it finds any, says so on the PR. The required names are the
# ones the fleet runner's pre-arm wrapper enforces, FLEET_QUEUE_REQUIRED_CHECKS
# (a JSON array); when that is unset, empty or unreadable, or the head's
# checks cannot be read, nothing is reported and the refusal reads as before.
ARM_ABSENT_CHECK_NOTICE_TICKS="${PR_QUEUE_ARM_ABSENT_CHECK_NOTICE_TICKS:-3}"
absent_required_checks() {  # <head-sha> -> required check names with no run or status on it, one per line
  local required runs statuses missing history
  required=$(jq -ce 'if type == "array" and length > 0 and all(.[]; type == "string") then . else error("none") end' \
    <<<"${FLEET_QUEUE_REQUIRED_CHECKS:-}" 2>/dev/null) || return 0
  # --paginate without --jq prints one JSON object per page; jq reads the stream.
  # A dependent job can be absent until its prerequisites finish. Defer
  # this diagnosis if a new run started since the PR snapshot. A stale
  # in_progress label with a terminal conclusion is already settled.
  runs=$(gh api --paginate "repos/$REPO/commits/$1/check-runs?per_page=100" 2>/dev/null \
    | jq -cs 'if length > 0 and all(.[]; (.check_runs | type) == "array")
                 and all(.[].check_runs[]; (.status // "completed") == "completed" or (.conclusion // "") != "")
              then [.[].check_runs[].name] else error("unsettled or unreadable") end' 2>/dev/null) || return 0
  statuses=$(gh api --paginate "repos/$REPO/commits/$1/status?per_page=100" 2>/dev/null \
    | jq -cs 'if length > 0 and all(.[]; (.statuses | type) == "array")
                 and all(.[].statuses[]; .state != "pending" and .state != "expected")
              then [.[].statuses[].context] else error("unsettled or unreadable") end' 2>/dev/null) || return 0
  missing=$(jq -cen --argjson req "$required" --argjson runs "$runs" --argjson statuses "$statuses" \
    '$req - ($runs + $statuses) | select(length > 0)' 2>/dev/null) || return 0
  # The latest attempt can omit a job that ran earlier on this same head.
  # Read history only for apparent omissions. Previous results establish
  # presence only, never success or the state of a current run.
  history=$(gh api --paginate "repos/$REPO/commits/$1/check-runs?filter=all&per_page=100" 2>/dev/null \
    | jq -cs 'if length > 0 and all(.[]; (.check_runs | type) == "array")
              then [.[].check_runs[].name] | unique else error("unreadable") end' 2>/dev/null) || return 0
  jq -rn --argjson missing "$missing" --argjson history "$history" '($missing - $history)[]' 2>/dev/null || true
}
absent_checks_notice() {  # <names, one per line> -> what to tell the PR about them
  local names
  names=$(jq -Rrs 'split("\n") | map(select(length > 0) | "`\(.)`")
                   | if length == 1 then "required check \(.[0])" else "required checks \(join(", "))" end' <<<"$1")
  # Only an all-Analyze list warrants the CodeQL-specific remedy.
  if grep -qv '^Analyze (' <<<"$1"; then
    echo "queue found no run or status for $names on this head. Check the workflow trigger and prerequisite jobs."
    return 0
  fi
  echo "$names never started on this head, so the queue cannot arm it. Update the branch from \`$BASE\` (\`gh pr update-branch\` when behind, otherwise push an empty commit from the agents' GitHub App) so CodeQL analysis starts on this head. A push makes the approval stale, so remove and re-add \`$LABEL\` once checks pass."
}
armed_by_script() {  # <pr> <enabledAt>
  local at
  [ -f "$ARMS_FILE" ] && [ -n "$2" ] || return 1
  at=$(awk -v n="$1" '$1 == n { t = $2 } END { if (t) print t }' "$ARMS_FILE") && [ -n "$at" ] || return 1
  jq -en --arg a "$at" --arg b "$2" '(($a | fromdateiso8601) - ($b | fromdateiso8601)) | (if . < 0 then -. else . end) <= 120' >/dev/null
}

# <pr> <pr-json> <verdict> -> why an armed sensitive PR must be disarmed; fails
# when it is delegable and still meets the body and veto-window conditions.
armed_sensitive_reason() {
  local class="${3%%$'\t'*}" why="${3#*$'\t'}" at blocker
  case "$class" in
    delegable) ;;
    unreadable-manifest|unreadable-diff) echo "sensitivity check could not run ($why)"; return 0 ;;
    reserved) echo "it touches $why, which the queue never arms, so $(hand_lander)"; return 0 ;;
    unreviewed) echo "it touches a governance-sensitive surface ($why) outside two-family review, so $(hand_lander)"; return 0 ;;
    *) echo "it touches a governance-sensitive surface ($why), so $(hand_lander)"; return 0 ;;
  esac
  at=$(latest_label_time "$1") && [ -n "$at" ] \
    || { echo "it touches a governance-sensitive surface ($why) and its $LABEL label time could not be read"; return 0; }
  if blocker=$(delegation_blocker "$2" "$at"); then
    echo "it touches a governance-sensitive surface ($why) and ${blocker#*$'\t'}"; return 0
  fi
  blocker=$(review_waived "$1" "$(jq -r .headRefOid <<<"$2")") || return 1
  echo "it touches a governance-sensitive surface ($why) and $blocker"
}

armed=$(q -c --arg b "$BASE" \
  'map(select(.isDraft == false and .baseRefName == $b and .autoMergeRequest != null)) | .[]' <<<"$prs") \
  || { log "could not read the open PRs; nothing done"; exit 1; }

disarmed=" "
hold_reason=""
# An operator's arm takes the slot: any queue arm alongside it is disarmed (it
# keeps its label and returns in turn), so there is never more than one arm.
operator_arm=$(jq -rs --arg l "$OPERATOR_ARMED_LABEL" \
  '[.[] | select(any(.labels[]?; .name == $l)) | .number] | first // empty' <<<"$armed") \
  || { log "could not read the armed PRs; nothing done"; exit 1; }
while read -r pr; do
  [ -n "$pr" ] || continue
  n=$(jq -r .number <<<"$pr")
  reason=""
  hand_notice=""
  opaque_stall=""
  verdict=""
  unreadable_disarm_head=""
  # The queue owns arming. An arm it did not make is disarmed, whoever made
  # it: agents never arm (AGENTS.md), and a hand-arm holds the queue's one
  # slot while usually not being mergeable (2026-09-27: seven hand-armed PRs,
  # none mergeable, stalled the queue for hours). Its label stays, so the
  # queue arms it in turn. The operator keeps a way to land a PR outside the
  # queue: an arm on a PR labelled $OPERATOR_ARMED_LABEL is left alone.
  # The operator's label is checked before arm attribution: an operator who
  # re-arms a PR moments after the queue armed it would otherwise match the
  # queue's own arm record (within its 120 s tolerance) and be disarmed.
  jq -e --arg l "$OPERATOR_ARMED_LABEL" 'any(.labels[]?; .name == $l)' <<<"$pr" >/dev/null && continue
  if ! armed_by_script "$n" "$(jq -r '.autoMergeRequest.enabledAt // empty' <<<"$pr")"; then
    reason="it was armed outside the queue"
    hand_notice="disarmed: this PR was armed by hand, outside the merge queue. The queue arms one PR at a time, and an arm it did not make holds that slot. Please don't re-arm it. If it carries \`$LABEL\`, the queue arms it in turn once its checks pass; if it does not, it waits for that label (AGENTS.md says who may apply it). The operator can land a PR outside the queue by labelling it \`$OPERATOR_ARMED_LABEL\` first."
  elif [ -n "$operator_arm" ]; then
    reason="the operator armed #$operator_arm, which takes the slot"
  elif held_by=$(operator_only "$pr"); then
    reason="it is labelled $held_by, which only the operator merges"
  elif held_by=$(held "$pr"); then
    reason="it is labelled $held_by, an explicit hold"
  elif verdict=$(sensitive_verdict "$pr") && sens_reason=$(armed_sensitive_reason "$n" "$pr" "$verdict"); then
    # Also for arms made before this check existed, or before the diff grew.
    # A delegated arm that still meets its conditions falls through with
    # $verdict set, which makes `review` a required check below.
    reason="$sens_reason"
    case "${verdict%%$'\t'*}" in
      unreadable-manifest)
        hold_reason="a disarmed PR's sensitivity check could not run" ;;
      unreadable-diff)
        hold_reason="a disarmed PR's sensitivity check could not run"
        unreadable_disarm_head=$(jq -r .headRefOid <<<"$pr") ;;
    esac
  elif ! q -e --arg l "$LABEL" 'labelled($l)' <<<"$pr" >/dev/null; then
    reason="its $LABEL label was removed"  # removing the label withdraws the approval
  elif subject_issue=$(arm_subject_issue "$n" "$pr"); then
    if [ "$subject_issue" = "legacy_signed" ]; then
      reason="it predates model-subject journaling and needs its signed subject added"
    else
      reason="its title or signature changed since it was armed"
    fi
    # Keep its queue position. The next tick re-arms it with the fresh subject.
    hold_reason="a disarmed PR needs its squash subject refreshed"
  elif [ "$(jq -r .mergeable <<<"$pr")" = "CONFLICTING" ]; then
    reason="CONFLICTING"
  elif still_rc=0; still_approved "$n" "$(jq -r .headRefOid <<<"$pr")" || still_rc=$?; [ "$still_rc" -ne 0 ]; then
    if [ "$still_rc" -eq 2 ]; then
      reason="its approval check could not run"
      hold_reason="a disarmed PR's approval check could not run"
    else
      reason="its head changed since the approval"
    fi
  elif unmet=$(REQUIRED_CHECKS="$REQUIRED_CHECKS${verdict:+ review}" unmet_required_checks "$pr") && [ -n "$unmet" ]; then
    # Anything but SUCCESS disarms: review is not a branch-protection check,
    # so an armed PR would otherwise merge without it (NEUTRAL means
    # unreviewed). MISSING/PENDING is usual for about a minute after a base
    # update; the PR keeps its place, since the tick stops here and the next
    # one re-arms it once the check passes.
    reason="$unmet is not passing"
    case " $unmet" in
      *=MISSING*|*=PENDING*) hold_reason="a disarmed PR is waiting on a required check" ;;
    esac
  elif [ "$(q 'parked | length' <<<"$pr")" -gt 0 ]; then
    reason="requires action on $(q -r parked_check_names <<<"$pr") (ACTION_REQUIRED)"
  elif [ "$(jq -r .mergeStateStatus <<<"$pr")" != "BEHIND" ] \
       && [ "$(q 'failed | length' <<<"$pr")" -gt 0 ] \
       && [ "$(q 'pending | length' <<<"$pr")" -eq 0 ]; then
    reason="checks failed on its current head"
  elif opaque_blocked "$pr"; then
    armed_at=$(jq -r '.autoMergeRequest.enabledAt // empty | select(startswith("0001-") | not)' <<<"$pr")
    if [ -n "$armed_at" ]; then
      held=$(minutes_since "$armed_at")
      grace="$OPAQUE_BLOCK_GRACE_MIN"
      [ "$(jq -r '.author.login // ""' <<<"$pr")" = "dependabot[bot]" ] \
        && grace="$DEPENDABOT_OPAQUE_BLOCK_GRACE_MIN"
      if [ "$held" -ge "$grace" ]; then
        reason="GitHub still reports BLOCKED after ${held}m without a visible failing, pending, or parked check"
        opaque_stall="$held"
      fi
    fi
  fi
  if [ -n "$reason" ]; then
    log "#$n armed but $reason; disarming so it stops holding the queue"
    if act gh pr merge "$n" -R "$REPO" --disable-auto; then
      disarmed="$disarmed$n "
      [ -z "$unreadable_disarm_head" ] || record_unreadable "queue-$n" "$unreadable_disarm_head" || true
      [ -n "$hand_notice" ] && notify "$n" hand-armed "$(jq -r .headRefOid <<<"$pr")" "$hand_notice"
      if [ -n "$opaque_stall" ]; then
        head=$(jq -r .headRefOid <<<"$pr")
        next_action="Reconcile the missing GitHub merge requirement or repair this exact head; completion is MERGED or CLOSED."
        record_attention "$n" "$head" "$(jq -r .mergeStateStatus <<<"$pr")" "$opaque_stall" "$next_action" \
          || log "#$n attention event could not be recorded ($ATTENTION_FILE)"
        notify "$n" opaque-blocked "$head" "disarmed after ${opaque_stall} minutes in an opaque BLOCKED state with no visible failing, pending, or approval-parked check. The queue has moved on. Reconcile the missing GitHub merge requirement or repair this exact head; completion is GitHub \`MERGED\` or \`CLOSED\`."
        mark_evaluated "$n"
        record_observation "$pr" armed automation_broken opaque-blocked "disarmed after ${opaque_stall}m in opaque BLOCKED state with no visible failing/pending/parked check"
        ATTENTION_RC=2
      fi
    else
      log "#$n disarm failed; nothing else done this tick"
      exit 0
    fi
  fi
done <<<"$armed"
if [ -n "$hold_reason" ]; then
  log "$hold_reason; nothing else armed this tick"
  exit 0
fi

# --- 2. approvals ---------------------------------------------------------------
# Runs every tick, before the slot check, so a PR labelled while another holds
# the slot is pinned as soon as the script sees the label, not when it reaches
# the head of the queue.
# A PR still carrying the declaration label is mid-promotion (step 0): its
# approval is pinned there, to the head that step validated, or withdrawn.
queued=$(q -c --arg b "$BASE" --arg l "$LABEL" --arg r "$READY_LABEL" \
  'map(select(.isDraft == false and .baseRefName == $b and .autoMergeRequest == null
              and labelled($l) and (labelled($r) | not))) | .[]' <<<"$prs") \
  || { log "could not read the queue; nothing done"; exit 1; }

# Order by when the label went on, which is the order the PRs were approved.
ordered=""
while read -r pr; do
  [ -n "$pr" ] || continue
  n=$(jq -r .number <<<"$pr")
  times=$(approval_times "$n") || { log "#$n timeline unreadable; skipped"; mark_evaluated "$n"; record_observation "$pr" queued automation_broken timeline-unreadable "timeline unreadable"; continue; }
  labelled_at=$(grep '^L ' <<<"$times" | cut -d' ' -f2 | sort | tail -1)
  pushed_at=$(grep '^C ' <<<"$times" | cut -d' ' -f2 | sort | tail -1)
  last_act=$({ grep '^A ' <<<"$times" || true; } | cut -d' ' -f2 | sort | tail -1)
  [ -n "$labelled_at" ] || { log "#$n has no readable label event; skipped"; mark_evaluated "$n"; record_observation "$pr" queued automation_broken timeline-unreadable "no readable $LABEL event" "$last_act"; continue; }
  head=$(jq -r .headRefOid <<<"$pr")
  pinned_line=$(pinned "$n" "$labelled_at") || { log "#$n approval state unreadable ($STATE_FILE); skipped"; mark_evaluated "$n"; record_observation "$pr" queued automation_broken state-unreadable "approval state unreadable" "$last_act"; continue; }
  verified_clean_merge=0
  if [ -n "$pushed_at" ] && [[ "$pushed_at" > "$labelled_at" ]]; then
    stale_ok=0
    if [ -n "$pinned_line" ]; then
      read -r pinned_sha pinned_fp pinned_prov <<<"$pinned_line"
      if [ "$pinned_sha" = "$head" ] && [ "$pinned_prov" = "clean_merge" ]; then
        stale_ok=1
      elif [ "$pinned_sha" != "$head" ]; then
        if merge_proof_locked_out "queue-merge-proof-$n" "$pr" queued "$n" "$head" "$pinned_sha" "$LABEL" diff-unreadable "$last_act"; then
          mark_evaluated "$n"
          continue
        fi
        proof_rc=0
        clean_base_merge_proof "$pinned_sha" "$head" || proof_rc=$?
        if [ "$proof_rc" -eq 0 ]; then
          clear_unreadable "queue-merge-proof-$n"
          stale_ok=1
          verified_clean_merge=1
        elif [ "$proof_rc" -eq 2 ]; then
          mark_evaluated "$n"
          handle_unreadable_merge_proof "queue-merge-proof-$n" "$pr" queued "$n" "$head" "$pinned_sha" "$LABEL" diff-unreadable "$last_act"
          continue
        fi
      fi
    fi
    if [ "$stale_ok" -ne 1 ]; then
      log "#$n has a commit from $pushed_at, after its approval at $labelled_at; remove and re-add $LABEL to approve it"
      notify "$n" stale-push "$head" "skipped: a commit from $pushed_at came after the \`$LABEL\` label ($labelled_at), so the approval no longer covers this head. Once validation passes again, the approval needs renewing: remove the label, then add it (AGENTS.md says who may)."
      mark_evaluated "$n"
      record_observation "$pr" queued needs_owner stale-push "skipped: commit from $pushed_at after $LABEL ($labelled_at); renew label" "$last_act"
      continue
    fi
  fi
  if [ -z "$pinned_line" ]; then
    # Pin a label the script sees soon after it went on. An older label with
    # no pin (the script was down, or its state was lost) no longer says what
    # was approved, unless late_pin_proof shows which head it covered.
    age=$(minutes_since "$labelled_at")
    late_rc=1
    if [ "$age" -gt "$PIN_WINDOW_MIN" ]; then
      late_rc=0
      late_pin_proof "$pr" "$n" "$labelled_at" "$age" "$times" || late_rc=$?
      if [ "$late_rc" -eq 2 ]; then
        log "#$n review runs on ${head:0:8} unreadable; cannot tell whether its approval can be pinned late; retried next tick"
        mark_evaluated "$n"
        record_observation "$pr" queued automation_broken required-unreadable "review runs unreadable for late pin" "$last_act"
        continue
      fi
      [ "$late_rc" -ne 0 ] || log "#$n approval at $labelled_at first seen ${age}m late; ${head:0:8} was its head before then and has not moved; pinning it"
    fi
    if [ "$age" -gt "$PIN_WINDOW_MIN" ] && [ "$late_rc" -ne 0 ]; then
      log "#$n approval at $labelled_at was never pinned and is ${age}m old; remove and re-add $LABEL to approve its head"
      notify "$n" unpinned "$head" "skipped: the \`$LABEL\` label went on at $labelled_at, more than ${PIN_WINDOW_MIN} minutes before the queue saw it, so it no longer says which head was approved. It needs renewing: remove the label, then add it (AGENTS.md says who may)."
      mark_evaluated "$n"
      record_observation "$pr" queued needs_owner unpinned "skipped: $LABEL unpinned after ${PIN_WINDOW_MIN}m; renew label" "$last_act"
      continue
    fi
    fp=$(fingerprint "$head") || { log "#$n diff unreadable; cannot record what was approved; skipped"; mark_evaluated "$n"; record_observation "$pr" queued automation_broken diff-unreadable "diff unreadable for approval pin" "$last_act"; continue; }
    pin "$n" "$head" "$labelled_at" "$fp" || { log "#$n could not record its approval; skipped"; continue; }
  else
    read -r pinned_sha pinned_fp pinned_prov <<<"$pinned_line"
    if [ "$pinned_sha" != "$head" ]; then
      fp=$(fingerprint "$head") || { log "#$n diff unreadable; skipped"; mark_evaluated "$n"; record_observation "$pr" queued automation_broken diff-unreadable "diff unreadable for approval verify" "$last_act"; continue; }
      if [ "$fp" != "$pinned_fp" ]; then
        if [ "$verified_clean_merge" -eq 1 ]; then
          log "#$n clean base merge from ${pinned_sha:0:8} to ${head:0:8} verified; carrying approval forward"
        else
          if merge_proof_locked_out "queue-merge-proof-$n" "$pr" queued "$n" "$head" "$pinned_sha" "$LABEL" diff-unreadable "$last_act"; then
            mark_evaluated "$n"
            continue
          fi
          proof_rc=0
          clean_base_merge_proof "$pinned_sha" "$head" || proof_rc=$?
          if [ "$proof_rc" -eq 0 ]; then
            clear_unreadable "queue-merge-proof-$n"
            verified_clean_merge=1
            log "#$n clean base merge from ${pinned_sha:0:8} to ${head:0:8} verified; carrying approval forward"
          elif [ "$proof_rc" -eq 2 ]; then
            mark_evaluated "$n"
            handle_unreadable_merge_proof "queue-merge-proof-$n" "$pr" queued "$n" "$head" "$pinned_sha" "$LABEL" diff-unreadable "$last_act"
            continue
          else
            log "#$n changed since its approval at ${pinned_sha:0:8}; remove and re-add $LABEL to approve ${head:0:8}"
            notify "$n" changed "$head" "skipped: the change differs from what was approved at \`${pinned_sha:0:8}\` (more than a base update). Once validation passes on \`${head:0:8}\`, the approval needs renewing: remove the \`$LABEL\` label, then add it (AGENTS.md says who may)."
            mark_evaluated "$n"
            record_observation "$pr" queued needs_owner changed "skipped: diff changed since approval at ${pinned_sha:0:8}; renew $LABEL" "$last_act"
            continue
          fi
        fi
      fi
      if [ "$verified_clean_merge" -eq 1 ]; then
        pin "$n" "$head" "$labelled_at" "$fp" clean_merge \
          || { log "#$n could not record its carried approval; skipped"; continue; }
      else
        pin "$n" "$head" "$labelled_at" "$fp" \
          || { log "#$n could not record its approval update; skipped"; continue; }
      fi
    fi
  fi
  ordered+="$labelled_at $n $head ${last_act:--}"$'\n'
done <<<"$queued"

# --- 3. a PR holds the slot ---------------------------------------------------
# Any armed PR on the base holds it, except one this tick just disarmed. A
# hand-armed PR counts even when it conflicts: the script never disarms it, so
# arming another would leave two armed the moment its conflict is resolved,
# which is exactly the parallel CI re-run the queue exists to prevent. A long
# hold is logged below.
holder=$(q -c --arg b "$BASE" --arg skip "$disarmed" \
  'map(select(.isDraft == false and .baseRefName == $b and .autoMergeRequest != null
              and (.number as $n | $skip | contains(" \($n) ") | not)))
   | sort_by(.number) | .[0] // empty' <<<"$prs") \
  || { log "could not read the open PRs; nothing done"; exit 1; }

# An operator arm in progress: ship.sh --auto-merge adds the label, then arms,
# in two calls. A PR carrying the label whose label went on in the last
# PR_QUEUE_OPERATOR_RESERVE_MIN minutes, not yet armed, reserves the slot, so a
# tick between the two calls does not arm another PR alongside it. A label
# older than that with no arm is a leftover and reserves nothing.
if [ -z "$holder" ]; then
  reserve_min="${PR_QUEUE_OPERATOR_RESERVE_MIN:-10}"
  for n in $(jq -r --arg b "$BASE" --arg l "$OPERATOR_ARMED_LABEL" \
      '.[] | select(.isDraft == false and .baseRefName == $b and .autoMergeRequest == null
                    and any(.labels[]?; .name == $l)) | .number' <<<"$prs"); do
    at=$(gh api --paginate "repos/$REPO/issues/$n/timeline" 2>/dev/null | jq -r --arg l "$OPERATOR_ARMED_LABEL" \
      '.[] | select(.event == "labeled" and .label.name == $l) | .created_at' | sort | tail -1) || at=""
    if [ -z "$at" ] || [ "$(minutes_since "$at")" -lt "$reserve_min" ]; then
      log "#$n was just labelled $OPERATOR_ARMED_LABEL and is not armed yet; holding the slot for the operator"
      exit 0
    fi
  done
fi

if [ -n "$holder" ]; then
  n=$(jq -r .number <<<"$holder")
  TICK_SLOT_HOLDER="$n"
  mark_evaluated "$n"
  # gh marshals a missing time as year 0001; treat that as unknown.
  armed_at=$(jq -r '.autoMergeRequest.enabledAt // empty | select(startswith("0001-") | not)' <<<"$holder")
  if [ -n "$armed_at" ]; then
    held=$(minutes_since "$armed_at")
    if [ "$held" -ge "$STALL_WARN_MIN" ]; then
      holder_state=$(jq -r .mergeStateStatus <<<"$holder")
      log "#$n has held the queue for ${held}m ($holder_state); needs a look"
      record_observation "$holder" armed automation_broken slot-stalled "held the armed slot for ${held}m ($holder_state)"
    fi
  fi
  if [ "$(jq -r .mergeStateStatus <<<"$holder")" = "BEHIND" ]; then
    holder_head=$(jq -r .headRefOid <<<"$holder")
    # The operator's label outranks arm attribution here as in the tidy loop:
    # a re-arm within the tolerance of the queue's own record is still theirs.
    if ! jq -e --arg l "$OPERATOR_ARMED_LABEL" 'any(.labels[]?; .name == $l)' <<<"$holder" >/dev/null \
       && armed_by_script "$n" "$armed_at"; then
      # No grace for the script's own arm: GitHub's updater can move the head
      # within a minute, and the arm must not outlive the head it validated.
      # Disarm now and update; the queue re-arms it once the new head passes.
      if [ "$(q 'failed | length' <<<"$holder")" -gt 0 ] && base_explains_failures "$holder"; then
        # Its failures are the base's: an update would only run CI against
        # the red base. Disarm and leave it to the queue's base-red wait.
        log "#$n armed and BEHIND; $(base_failure_names "$holder") also failing on $BASE; disarming without an update"
        act gh pr merge "$n" -R "$REPO" --disable-auto || log "#$n disarm failed"
        exit 0
      elif [ "$(q 'failed | length' <<<"$holder")" -gt 0 ] && base_pending_explains_failures "$holder"; then
        # Base CI for its failing checks has not finished yet. Disarm and wait
        # rather than updating onto an unverified base.
        log "#$n armed and BEHIND; $(base_failure_names "$holder") still pending on $BASE; disarming without an update"
        act gh pr merge "$n" -R "$REPO" --disable-auto || log "#$n disarm failed"
        exit 0
      fi
      log "#$n armed and BEHIND; disarming to update"
      act gh pr merge "$n" -R "$REPO" --disable-auto || { log "#$n disarm failed; not updating"; exit 0; }
      update_pr_branch "$n" "$holder_head" || true
    else
      # A hand-armed PR is the operator's: only update it, after the grace.
      moved=$(gh api "repos/$REPO/commits/$BASE" --jq .commit.committer.date) || moved=""
      if [ -n "$moved" ]; then
        # Measure from whichever came later: the base moving, or the arming.
        since=$(jq -rn --arg a "$moved" --arg b "${armed_at:-$moved}" '[$a, $b] | max')
        idle=$(minutes_since "$since")
        if [ "$idle" -ge "$BASE_GRACE_MIN" ]; then
          log "#$n armed and BEHIND, ${idle}m without GitHub updating it; updating"
          update_pr_branch "$n" "$holder_head" || true
        fi
      fi
    fi
  fi
  exit 0
fi

# --- 4. the queue ---------------------------------------------------------------
# "merge after #N" / "merge after owner/repo#N" in the body: wait until N merges.
dependency_open() {
  local pr="$1" dep repo num state
  for dep in $(jq -r '.body // ""' <<<"$pr" \
      | grep -oiE 'merge after ([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)?#[0-9]+' \
      | sed -E 's/^[Mm][Ee][Rr][Gg][Ee] [Aa][Ff][Tt][Ee][Rr] //'); do
    repo="${dep%#*}"; num="${dep##*#}"
    [ -n "$repo" ] || repo="$REPO"
    state=$(gh pr view "$num" -R "$repo" --json state --jq .state 2>/dev/null) || state="UNREADABLE"
    if [ "$state" != "MERGED" ] && [ "$state" != "CLOSED" ]; then
      echo "$repo#$num ($state)"
      return 0
    fi
  done
  return 1
}

while read -r labelled_at n head last_act; do
  [ -n "${n:-}" ] || continue
  pr=$(jq -c --argjson n "$n" '.[] | select(.number == $n)' <<<"$prs")

  # Retain only the current approval and head, even on A -> B -> A.
  wait_slot="required-wait-$n"
  wait_key="$head:$labelled_at"
  waits=$(unreadable_ticks "$wait_slot" "$wait_key")
  if [ "$waits" -eq 0 ]; then
    clear_unreadable "$wait_slot"
  fi

  if held_by=$(operator_only "$pr"); then
    log "#$n is labelled $held_by; the operator merges it by hand; skipped"
    notify "$n" operator-only "$head" "not armed: this PR is labelled \`$held_by\`, so the operator merges it by hand (docs/SCOPE_AND_THREAT_MODEL.md). The queue has moved on to the next PR."
    mark_evaluated "$n"
    record_observation "$pr" queued needs_owner operator-only "not armed: labelled $held_by (operator merges by hand)" "$last_act"
    continue
  fi

  if held_by=$(held "$pr"); then
    log "#$n is labelled $held_by, an explicit hold; skipped"
    notify "$n" held "$head" "not armed: this PR is labelled \`$held_by\`, an explicit hold. Its approval stands; remove the label and the queue takes it in turn."
    mark_evaluated "$n"
    record_observation "$pr" queued needs_owner held "not armed: explicit hold label $held_by" "$last_act"
    continue
  fi

  # Before any wait (mergeability, review): a sensitive PR the queue will not
  # take yet is skipped, so it never holds the order. An unreadable manifest or
  # compare holds briefly without false notices, then fails the tick (manifest)
  # or posts a hand-merge notice and skips (compare) after UNREADABLE_TICKS.
  delegated=""
  if verdict=$(sensitive_verdict "$pr"); then
    class="${verdict%%$'\t'*}"
    why="${verdict#*$'\t'}"
    [ "$class" = "unreadable-manifest" ] || [ "$class" = "unreadable-diff" ] || clear_unreadable "queue-$n"
    case "$class" in
      delegable) ;;
      unreadable-manifest)
        log "#$n queued, but $why; nothing armed this tick"
        exit 0 ;;
      unreadable-diff)
        if ! record_unreadable "queue-$n" "$head"; then
          log "#$n queued, $why, and state could not be recorded ($UNREADABLE_FILE); nothing armed this tick"
          exit 0
        fi
        tries=$(unreadable_ticks "queue-$n" "$head")
        if [ "$tries" -ge "$UNREADABLE_TICKS" ]; then
          log "#$n queued, but $why ($tries times on ${head:0:8}); $(hand_lander); no longer holding the queue, trying the next PR"
          notify "$n" sensitive-unreadable "$head" "not armed: $why across $tries checks, so governance sensitivity could not be verified and $(hand_lander) (docs/dev/GOVERNANCE_SENSITIVITY.md). The queue has moved on to the next PR, and retries this check on later ticks."
          mark_evaluated "$n"
          record_observation "$pr" queued automation_broken sensitive-unreadable "not armed: $why across $tries checks" "$last_act"
          continue
        fi
        log "#$n queued, but $why ($tries of $UNREADABLE_TICKS on ${head:0:8}); nothing armed this tick"
        exit 0 ;;
      reserved)
        log "#$n touches $why, which the queue never arms; $(hand_lander); skipped"
        notify "$n" sensitive-reserved "$head" "not armed: this diff touches \`$why\`. The queue never arms a change to the sensitivity manifest, its checker or its CI workflow, so $(hand_lander) (docs/dev/GOVERNANCE_SENSITIVITY.md). The queue has moved on to the next PR."
        mark_evaluated "$n"
        record_observation "$pr" queued needs_owner sensitive-reserved "not armed: touches $why; direct land after green CI + two-family review" "$last_act"
        continue ;;
      unreviewed)
        log "#$n touches a governance-sensitive surface ($why) outside two-family review; $(hand_lander); skipped"
        notify "$n" sensitive-unreviewed "$head" "not armed: this diff touches a governance-sensitive surface (\`$why\`), and scripts/dev/review_policy.json on the base does not put any file in it under two-family review, so $(hand_lander) (docs/dev/GOVERNANCE_SENSITIVITY.md). The queue has moved on to the next PR."
        mark_evaluated "$n"
        record_observation "$pr" queued needs_owner sensitive-unreviewed "not armed: governance-sensitive surface ($why) outside second_family_paths" "$last_act"
        continue ;;
      *)
        log "#$n touches a governance-sensitive surface ($why); $(hand_lander); skipped"
        notify "$n" sensitive "$head" "not armed: this diff touches a governance-sensitive surface (\`$why\`, per scripts/dev/governance_sensitivity_manifest.tsv), so $(hand_lander) (docs/SCOPE_AND_THREAT_MODEL.md). The queue has moved on to the next PR."
        mark_evaluated "$n"
        record_observation "$pr" queued needs_owner sensitive "not armed: governance-sensitive surface ($why)" "$last_act"
        continue ;;
    esac
    if blocker=$(delegation_blocker "$pr" "$labelled_at"); then
      log "#$n touches a governance-sensitive surface ($why): ${blocker#*$'\t'}; skipped"
      mark_evaluated "$n"
      case "${blocker%%$'\t'*}" in
        effect)
          notify "$n" sensitive-no-effect "$head" "not armed: this diff touches a governance-sensitive surface (\`$why\`), and the PR body has no \`Expected effect:\` line. The queue lands such a PR only when the body states the expected effect on pause and verdict rates on one line starting \`Expected effect:\` (docs/dev/GOVERNANCE_SENSITIVITY.md). The queue has moved on to the next PR."
          record_observation "$pr" queued needs_owner sensitive-no-effect "not armed: governance-sensitive ($why) missing Expected effect: line" "$last_act" ;;
        window)
          # Keyed by the label time, so a renewed label gets a fresh notice.
          notify "$n" "sensitive-veto-window-$labelled_at" "$head" "veto window open: this diff touches a governance-sensitive surface (\`$why\`). ${blocker#*$'\t'} ($VETO_WINDOW_MIN minutes after the \`$LABEL\` label at $labelled_at). Removing \`$LABEL\` before then vetoes it; re-adding the label starts the window again. After that the queue arms it once its \`review\` check has passed on this head.$(effect=$(expected_effect "$pr" | cut -c1-300) && [ -n "$effect" ] && printf ' Stated effect: %s' "$effect")" ;;
      esac
      continue
    fi
    if waived=$(review_waived "$n" "$head"); then
      log "#$n touches a governance-sensitive surface ($why): $waived; waiting for two reviewing families; skipped"
      notify "$n" sensitive-waived "$head" "not armed: this diff touches a governance-sensitive surface (\`$why\`), and $waived. The queue lands such a PR only once its \`review\` check shows two reviewing families on this head; it checks again on every tick and arms it then (docs/dev/GOVERNANCE_SENSITIVITY.md). The queue has moved on to the next PR."
      mark_evaluated "$n"
      record_observation "$pr" queued needs_owner sensitive-waived "not armed: governance-sensitive ($why) needs two reviewing families ($waived)" "$last_act"
      continue
    fi
    delegated=" review"
  else
    clear_unreadable "queue-$n"
  fi

  if dep=$(dependency_open "$pr"); then
    log "#$n waits on $dep (merge after); skipped"
    mark_evaluated "$n"
    continue
  fi

  # A previously stalled opaque head stays out of the queue until GitHub's
  # state becomes explainable or changes. Re-arming the same unchanged head
  # would recreate the invisible hours-long stall on every other tick.
  if opaque_blocked "$pr" && has_opaque_attention "$n" "$head"; then
    log "#$n remains opaquely BLOCKED on ${head:0:8}; attention receipt is active; skipped"
    mark_evaluated "$n"
    record_observation "$pr" queued automation_broken opaque-blocked "remains opaquely BLOCKED on ${head:0:8} (attention receipt active)" "$last_act"
    ATTENTION_RC=2
    continue
  fi

  case "$(jq -r .mergeable <<<"$pr")" in
    MERGEABLE) ;;
    CONFLICTING)
      log "#$n queued but CONFLICTING; skipped"
      notify "$n" conflicting "$head" "skipped: this PR conflicts with master. Once master is merged in and validation passes again, the approval needs renewing (remove the \`$LABEL\` label, then add it), by whoever the delivery contract (AGENTS.md) says may apply it."
      mark_evaluated "$n"
      record_observation "$pr" queued needs_owner conflicting "skipped: conflicts with $BASE; merge $BASE and renew $LABEL" "$last_act"
      continue ;;
    # GitHub is still computing mergeability, typically right after a merge.
    # Wait for it rather than letting a later PR jump the order.
    *) exit 0 ;;
  esac


  if [ "$(q 'parked | length' <<<"$pr")" -gt 0 ]; then
    clear_unreadable "$wait_slot"
    parked_names=$(q -r parked_check_names <<<"$pr")
    log "#$n requires action on $parked_names (ACTION_REQUIRED); skipped"
    notify "$n" parked "$head" "skipped: $parked_names reported ACTION_REQUIRED. See the check details for the action needed on this head."
    mark_evaluated "$n"
    record_observation "$pr" queued needs_owner parked "skipped: $parked_names reported ACTION_REQUIRED" "$last_act"
    # A missing second model family on a sensitive PR also reports review=ACTION_REQUIRED;
    # mirror step 0 by requesting shared-host review once unless explicitly held
    # or the per-PR review runs lookup itself failed this tick.
    if [[ "$review_runs_unreadable" != *" $n "* ]] \
       && q -e 'any(parked[]; (.name // .context) == "review")' <<<"$pr" >/dev/null \
       && ! q -e --arg a "$REVIEW_REQUEST_LABEL" --arg h "$REVIEW_HOLD_LABEL" 'labelled($a) or labelled($h)' <<<"$pr" >/dev/null; then
      log "#$n queued with review=ACTION_REQUIRED; requesting review via $REVIEW_REQUEST_LABEL"
      act gh pr edit "$n" -R "$REPO" --add-label "$REVIEW_REQUEST_LABEL" \
        || log "#$n could not be labelled $REVIEW_REQUEST_LABEL; retried next tick"
    fi
    continue
  fi

  failed=$(q 'failed | length' <<<"$pr")
  has_retried=0
  if jq -e --arg l "$RETRIED_LABEL" 'any(.labels[]?; .name == $l)' <<<"$pr" >/dev/null; then
    has_retried=1
  fi
  if [ "$has_retried" -eq 1 ]; then
    prev_retried=$(retried_head "$n")
    if [ -n "$prev_retried" ] && [ "$prev_retried" != "$head" ]; then
      log "#$n: clearing stale $RETRIED_LABEL from prior head ${prev_retried:0:8}"
      if act gh pr edit "$n" -R "$REPO" --remove-label "$RETRIED_LABEL"; then
        clear_retried_head "$n"
        has_retried=0
      else
        log "#$n: could not remove stale $RETRIED_LABEL; skipped"
        continue
      fi
    elif [ -z "$prev_retried" ] && [ "$failed" -gt 0 ]; then
      record_retried_head "$n" "$head" || log "#$n could not record retried head ($RETRIED_HEADS_FILE)"
    fi
  fi
  # Failures the base shares are the base's: no re-run, no update onto it, and
  # a retry already spent on them is handed back, so the PR gets a fresh run
  # once the base is green instead of staying parked under the marker (#3468
  # keeps a retried head off update-branch while the base is green).
  if [ "$failed" -gt 0 ] && base_explains_failures "$pr"; then
    mark_evaluated "$n"
    # Its other checks still running may yet fail on their own: no verdict,
    # no update and no hand-back until they finish.
    [ "$(q 'pending | length' <<<"$pr")" -eq 0 ] || continue
    failed_names=$(base_failure_names "$pr")
    log "#$n: $failed_names also failing on $BASE at ${tick_base_sha:0:8}; waiting for $BASE (no retry spent)"
    kept_retried=0
    if [ "$has_retried" -eq 1 ]; then
      kept_retried=1
      if [ -e "$BASE_RED_HANDBACKS_FILE" ] && [ ! -r "$BASE_RED_HANDBACKS_FILE" ]; then
        log "#$n: hand-back record unreadable ($BASE_RED_HANDBACKS_FILE); $RETRIED_LABEL left on"
      elif base_red_handed_back "$n" "${labelled_at:--}"; then
        log "#$n: $RETRIED_LABEL was already handed back once for this approval; left on"
      elif ! record_base_red_handback "$n" "${labelled_at:--}"; then
        log "#$n: could not record the hand-back ($BASE_RED_HANDBACKS_FILE); $RETRIED_LABEL left on"
      elif act gh pr edit "$n" -R "$REPO" --remove-label "$RETRIED_LABEL"; then
        clear_retried_head "$n" || true
        kept_retried=0
        log "#$n: $RETRIED_LABEL handed back; $BASE fails the same checks"
      else
        forget_base_red_handback "$n" || true
        kept_retried=2  # the label is still on; no notice until a tick settles it
        log "#$n: could not remove $RETRIED_LABEL; retried next tick"
      fi
    fi
    if [ "$kept_retried" -eq 2 ]; then
      :  # the next tick removes the label or leaves it, and says which
    elif [ "$kept_retried" -eq 1 ]; then
      notify "$n" base-red-retried "$head" "waiting: $failed_names also fail on \`$BASE\` at \`${tick_base_sha:0:12}\`, so the queue cannot tell whether these failures are this PR's. \`$RETRIED_LABEL\` stays on (its one hand-back for this approval is used or could not be recorded), so the queue will not update this PR by itself. Once \`$BASE\` is green, remove \`$RETRIED_LABEL\` to give it a fresh run."
    else
      notify "$n" base-red "$head" "waiting: $failed_names also fail on \`$BASE\` at \`${tick_base_sha:0:12}\`, so the queue cannot tell whether these failures are this PR's. It spends no retry on them and updates this PR once \`$BASE\` is green, when a failure of its own shows."
    fi
    record_observation "$pr" queued automation_broken base-red "waiting: $failed_names also failing on $BASE" "$last_act"
    continue
  fi
  if [ "$failed" -gt 0 ] && base_pending_explains_failures "$pr"; then
    mark_evaluated "$n"
    [ "$(q 'pending | length' <<<"$pr")" -eq 0 ] || continue
    failed_names=$(base_failure_names "$pr")
    log "#$n: $failed_names still pending on $BASE at ${tick_base_sha:0:8}; waiting for $BASE (no retry spent)"
    record_observation "$pr" queued automation_broken base-pending "waiting: $failed_names still pending on $BASE" "$last_act"
    continue
  fi
  infra_state_ok=1
  infra_attempts=0
  infra_next_at=0
  if [ "$INFRA_RETRY_MAX" -gt 0 ]; then
    if infra_state=$(infra_retry_state "$n" "$labelled_at"); then
      read -r infra_attempts infra_next_at <<<"$infra_state"
    else
      infra_state_ok=0
    fi
  fi
  pr_merge_state=$(jq -r .mergeStateStatus <<<"$pr")
  infra_run=""
  if [ "$failed" -gt 0 ] && [ "$INFRA_RETRY_MAX" -gt 0 ]; then
    infra_run=$(macos_runner_candidate_run "$pr") || infra_run=""
  fi
  pr_behind=0
  if [ "$pr_merge_state" = "BEHIND" ]; then
    pr_behind=1
  elif [ "$failed" -gt 0 ] && [ "$has_retried" -eq 0 ] \
       && [ "$(q 'pending | length' <<<"$pr")" -eq 0 ] \
       && [ "$infra_attempts" -eq 0 ] && [ "$infra_state_ok" -eq 1 ] \
       && head_behind_base "$head"; then
    pr_behind=1
  fi
  if [ "$failed" -gt 0 ] && { [ "$pr_behind" -eq 0 ] || [ "$has_retried" -eq 1 ] || [ "$infra_attempts" -gt 0 ] || [ "$infra_state_ok" -eq 0 ] || [ -n "$infra_run" ]; }; then
    # An unretried BEHIND PR is updated onto the fresh base first; once its
    # retry is spent on this head (or an unrecorded pre-existing label), or while
    # an infra-retry lineage is in backoff (including initial cooldown) or
    # exhausted, base moves do not loop it back into update-branch.
    if [ "$(q 'pending | length' <<<"$pr")" -gt 0 ]; then
      continue  # its run is still going; failed jobs can be re-run once it ends
    fi
    if [ -n "$infra_run" ]; then
      infra_rc=0
      infra_failed_epoch=$(classify_infra_failure "$infra_run" "$head") || infra_rc=$?
      case "$infra_failed_epoch" in ''|*[!0-9]*) infra_failed_epoch=0 ;; esac
      if [ "$infra_rc" -eq 2 ]; then
        clear_unreadable "queue-infra-$n"
        log "#$n: unassigned-runner retry already in progress or in CI grace on run $infra_run; trying next PR"
        mark_evaluated "$n"
        continue
      elif [ "$infra_rc" -ge 3 ]; then
        mark_evaluated "$n"
        if ! record_unreadable "queue-infra-$n" "$head"; then
          log "#$n: unassigned-runner classification unreadable on run $infra_run, and state could not be recorded ($UNREADABLE_FILE); deferring and trying next PR"
          record_observation "$pr" queued automation_broken infra-unreadable "unassigned-runner classification temporarily unreadable" "$last_act"
          continue
        fi
        tries=$(unreadable_ticks "queue-infra-$n" "$head")
        if [ "$tries" -ge "$UNREADABLE_TICKS" ]; then
          log "#$n: unassigned-runner classification unreadable on run $infra_run across $tries ticks; trying next PR"
          notify "$n" infra-unreadable "$head" "skipped: \`macos platform tests\` failure on run \`$infra_run\` could not be classified across $tries consecutive checks. Re-run the workflow or check CI manually."
          record_observation "$pr" queued automation_broken infra-unreadable "unassigned-runner classification unreadable across $tries checks" "$last_act"
        else
          log "#$n: unassigned-runner classification temporarily unreadable on run $infra_run ($tries of $UNREADABLE_TICKS); deferring and trying next PR"
          record_observation "$pr" queued automation_broken infra-unreadable "unassigned-runner classification temporarily unreadable ($tries/$UNREADABLE_TICKS)" "$last_act"
        fi
        continue
      elif [ "$infra_rc" -eq 0 ]; then
        clear_unreadable "queue-infra-$n"
        if [ "$infra_state_ok" -ne 1 ]; then
          log "#$n: infra retry state unreadable ($INFRA_RETRIES_FILE); skipping retry"
          mark_evaluated "$n"
          record_observation "$pr" queued automation_broken state-unreadable "infra retry state unreadable" "$last_act"
          continue
        fi
        now_epoch=$(date -u +%s)
        if [ "$infra_attempts" -ge "$INFRA_RETRY_MAX" ]; then
          log "#$n: macOS runner starvation exhausted ($infra_attempts/$INFRA_RETRY_MAX) on run $infra_run; skipped"
          mark_evaluated "$n"
          notify "$n" infra-exhausted "$head" "skipped: \`macos platform tests\` exhausted $infra_attempts automatic macOS runner recovery attempt(s) (repeated runner unavailability or refused re-runs). Re-run the workflow once runners recover, or remove and re-add \`$LABEL\` to reset retries."
          record_observation "$pr" queued automation_broken infra-exhausted "skipped: macos platform tests exhausted $infra_attempts automatic recovery attempts" "$last_act"
          continue
        fi
        next_attempts=$((infra_attempts + 1))
        wait_until="$infra_next_at"
        if [ "$infra_failed_epoch" -gt 0 ]; then
          cool_until=$(( infra_failed_epoch + $(infra_backoff_seconds "$next_attempts") ))
          [ "$cool_until" -gt "$wait_until" ] && wait_until="$cool_until"
        fi
        if [ "$now_epoch" -lt "$wait_until" ]; then
          rem_min=$(( (wait_until - now_epoch + 59) / 60 ))
          log "#$n: macOS runner starvation on run $infra_run; backoff ${rem_min}m remaining (retry $next_attempts of $INFRA_RETRY_MAX); trying next PR"
          mark_evaluated "$n"
          continue
        fi
        next_at=$(( now_epoch + $(infra_backoff_seconds $((next_attempts + 1))) ))
        # Persist first: if state cannot be recorded, re-running would repeat forever.
        if ! record_infra_retry "$n" "$labelled_at" "$next_attempts" "$next_at"; then
          log "#$n: could not record infra retry state ($INFRA_RETRIES_FILE); not re-running"
          mark_evaluated "$n"
          record_observation "$pr" queued automation_broken state-unreadable "could not persist infra retry state" "$last_act"
          continue
        fi
        if [ "$pr_behind" -eq 1 ]; then
          log "#$n: macOS runner starvation backoff elapsed while BEHIND; updating onto $BASE (infra retry $next_attempts of $INFRA_RETRY_MAX)"
          act gh pr update-branch "$n" -R "$REPO" || log "#$n: infra backoff update-branch failed (counted as attempt $next_attempts of $INFRA_RETRY_MAX)"
          mark_evaluated "$n"
          exit 0
        fi
        if infra_out=$(act gh run rerun "$infra_run" --failed -R "$REPO" 2>&1); then
          [ -n "$infra_out" ] && echo "$infra_out"
          log "#$n: macOS runner starvation on run $infra_run; started infra retry $next_attempts of $INFRA_RETRY_MAX (without $RETRIED_LABEL); trying next PR"
        elif grep -qiE "already running|already in progress|status is (in_progress|queued|waiting|pending|requested)" <<<"$infra_out"; then
          record_infra_retry "$n" "$labelled_at" "$infra_attempts" "$infra_next_at" || true
          log "#$n: run $infra_run already in progress; trying next PR without burning infra retry"
        else
          log "#$n: infra rerun of $infra_run refused (counted as attempt $next_attempts of $INFRA_RETRY_MAX): $(tr '\n' ' ' <<<"$infra_out" | cut -c1-300)"
        fi
        mark_evaluated "$n"
        continue
      else
        clear_unreadable "queue-infra-$n"
      fi
    fi
    if [ "$pr_behind" -eq 0 ] || [ "$has_retried" -eq 1 ]; then
      # Reset only when handling the failure here. An unretried BEHIND
      # head can still be waiting for a different required check below.
      clear_unreadable "$wait_slot"
      if [ "$has_retried" -eq 1 ]; then
        failed_names=$(q -r 'failed | map(.name // .context) | unique | join(", ")' <<<"$pr")
        mark_evaluated "$n"
        if [ "$(refused_reruns "$n" "$head")" -ge "$RERUN_TRIES" ]; then
          log "#$n: GitHub would not re-run its failed checks on ${head:0:8}; skipped until $RETRIED_LABEL is removed"
          record_observation "$pr" queued automation_broken rerun-refused "skipped: GitHub refused to re-run $failed_names; re-run/fix and remove $RETRIED_LABEL" "$last_act"
          continue
        fi
        log "#$n: $failed check(s) still failing after one retry; skipped until $RETRIED_LABEL is removed"
        notify "$n" failing "$head" "skipped: $failed_names still failing after one automatic re-run. Fix it, then remove the \`$RETRIED_LABEL\` label."
        record_observation "$pr" queued needs_owner failing "skipped: $failed_names still failing after auto-retry; fix and remove $RETRIED_LABEL" "$last_act"
        continue
      fi
      runs=$(q -r 'failed | [.[] | (.detailsUrl // .targetUrl // "")
                             | capture("/actions/runs/(?<id>[0-9]+)") | .id]
                   | unique | .[]' <<<"$pr") \
        || { log "#$n could not read its failing checks; skipped"; continue; }
      if [ -z "$runs" ]; then
        log "#$n: $failed failing check(s) are not Actions runs; skipped"
        mark_evaluated "$n"
        record_observation "$pr" queued needs_owner failing "skipped: failing non-Actions check(s)" "$last_act"
        continue
      fi
      # Mark first: if the marker cannot be applied, re-running would repeat forever.
      act gh pr edit "$n" -R "$REPO" --add-label "$RETRIED_LABEL" \
        || { log "#$n could not apply $RETRIED_LABEL; not re-running"; continue; }
      record_retried_head "$n" "$head" || log "#$n could not record retried head ($RETRIED_HEADS_FILE)"
      started=0
      for run in $runs; do
        if out=$(act gh run rerun "$run" --failed -R "$REPO" 2>&1); then
          started=$((started + 1))
          [ -n "$out" ] && echo "$out"
        else
          log "#$n: run $run did not re-run: $(tr '\n' ' ' <<<"$out" | cut -c1-300)"
        fi
      done
      if [ "$started" -eq 0 ]; then
        if ! record_refused_rerun "$n" "$head"; then
          # Uncounted, the tries never run out: keep the marker rather than loop.
          log "#$n: no re-run started, and the refusal could not be recorded ($RERUNS_FILE); leaving $RETRIED_LABEL on"
          continue
        fi
        tries=$(refused_reruns "$n" "$head")
        if [ "$tries" -ge "$RERUN_TRIES" ]; then
          # Toggling the label every tick would bury the PR's timeline (#3036).
          failed_names=$(q -r 'failed | map(.name // .context) | unique | join(", ")' <<<"$pr")
          log "#$n: no re-run started in $tries tries on ${head:0:8}; leaving $RETRIED_LABEL on"
          notify "$n" rerun-refused "$head" "skipped: GitHub would not re-run $failed_names ($tries tries on this head). Re-run or fix it by hand, then remove the \`$RETRIED_LABEL\` label."
          mark_evaluated "$n"
          record_observation "$pr" queued automation_broken rerun-refused "skipped: GitHub refused to re-run $failed_names ($tries tries)" "$last_act"
        elif act gh pr edit "$n" -R "$REPO" --remove-label "$RETRIED_LABEL"; then
          clear_retried_head "$n" || true
          log "#$n: no re-run started; retry not spent ($tries of $RERUN_TRIES)"
        else
          log "#$n: no re-run started, and $RETRIED_LABEL could not be removed; remove it by hand to retry"
        fi
      else
        log "#$n: $failed failing check(s); re-ran $started run(s) once"
      fi
      continue
    fi
  elif [ "$failed" -eq 0 ] && [ "$has_retried" -eq 1 ] && [ "$(q 'pending | length' <<<"$pr")" -eq 0 ]; then
    log "#$n: checks passed; clearing stale $RETRIED_LABEL"
    act gh pr edit "$n" -R "$REPO" --remove-label "$RETRIED_LABEL" \
      && { clear_retried_head "$n" || true; } \
      || log "#$n: could not remove $RETRIED_LABEL; retried next tick"
  fi
  # A PR with an active infra retry whose rollup now shows only pending checks
  # (failed=0, pending>0) yields the slot rather than arming across a scarce
  # macOS runner wait or replacing its in-flight head with update-branch.
  if [ "$failed" -eq 0 ] && [ "$infra_attempts" -gt 0 ] && [ "$(q 'pending | length' <<<"$pr")" -gt 0 ]; then
    log "#$n: infra retry $infra_attempts of $INFRA_RETRY_MAX still pending; trying next PR"
    mark_evaluated "$n"
    continue
  fi
  # Clear infra-retry budget only once the affected Tests checks actually
  # concluded cleanly (`test (3.12)` SUCCESS and `macos platform tests` SUCCESS
  # or SKIPPED) — never on an empty, review-only, or partial rollup.
  if [ "$failed" -eq 0 ] \
     && [ "$(q 'pending | length' <<<"$pr")" -eq 0 ] \
     && [ "$(q 'any(rollup[]; (.name // .context // "") == "test (3.12)" and ((.conclusion // .state // "") == "SUCCESS")) and any(rollup[]; (.name // .context // "") == "macos platform tests" and ((.conclusion // .state // "") == "SUCCESS" or (.conclusion // .state // "") == "SKIPPED"))' <<<"$pr")" = "true" ]; then
    clear_infra_retries "$n" || true
  fi

  # A delegated sensitive PR needs `review` to have passed, stated here and
  # not left to the auth-path rule that normally implies it.
  unmet=$(REQUIRED_CHECKS="$REQUIRED_CHECKS$delegated" unmet_required_checks "$pr")
  # Give freshly updated heads time to finish CI before another merge
  # moves the base. A stuck check must not reserve an unarmed slot forever.
  case "$unmet" in
    *=MISSING*|*=PENDING*)
      if [ "$waits" -lt "$REQUIRED_WAIT_TICKS" ]; then
        if ! record_unreadable "$wait_slot" "$wait_key"; then
          log "#$n could not record wait for $unmet; holding the queue"
          exit 0
        fi
        waits=$(unreadable_ticks "$wait_slot" "$wait_key")
      fi
      if [ "$waits" -lt "$REQUIRED_WAIT_TICKS" ]; then
        log "#$n waiting on $unmet (must pass before arming)"
        exit 0
      fi
      log "#$n still waiting on $unmet after $waits observations; trying next PR"
      if [[ "$unmet" == *=MISSING* ]]; then
        notify "$n" required-missing "$head" "not armed: still waiting on \`$unmet\` after $waits queue checks, so the PRs behind it are no longer held. For a missing \`review\` check, ensure the review-gate workflow ran on this head (update the branch from \`$BASE\` or run \`scripts/dev/review.sh\`); for other missing checks, verify the workflow triggered on this head. The queue tries this PR again on every tick."
      fi
      mark_evaluated "$n"
      record_observation "$pr" queued automation_broken required-wait "still waiting on $unmet after $waits observations" "$last_act"
      continue ;;
    *) if [ "$waits" -gt 0 ]; then clear_unreadable "$wait_slot"; fi ;;
  esac
  if [ -n "$unmet" ] \
     && ! { [ "$pr_behind" -eq 1 ] && [ "$failed" -gt 0 ] && [ "$has_retried" -eq 0 ] \
            && unmet_only_failing_non_review "$unmet"; }; then
    log "#$n: $unmet (must pass before arming); skipped"
    notify "$n" required "$head" "skipped: \`$unmet\`. The queue arms a PR only after these pass; for \`review\`, run \`scripts/dev/review.sh\` and fix or dispose its findings (NEUTRAL means unreviewed)."
    mark_evaluated "$n"
    case " $unmet" in
      *"could not be read"*|*"could not be checked"*)
        record_observation "$pr" queued automation_broken required-unreadable "skipped: $unmet" "$last_act" ;;
      *)
        record_observation "$pr" queued needs_owner required "skipped: $unmet (must pass before arming)" "$last_act" ;;
    esac
    # Mirror step 0: when a queued PR is held on an unreviewed `review`
    # check (e.g. a base merge reset an auth-path PR to NEUTRAL), ask the
    # shared review sweep for it once unless explicitly held. Skip when the
    # policy or diff itself could not be read (transient API error).
    case " $unmet" in
      *"could not be read"*|*"could not be checked"*) ;;
      *review=NEUTRAL*)
        if ! q -e --arg a "$REVIEW_REQUEST_LABEL" --arg h "$REVIEW_HOLD_LABEL" 'labelled($a) or labelled($h)' <<<"$pr" >/dev/null; then
          log "#$n queued and waiting on review; requesting review via $REVIEW_REQUEST_LABEL"
          act gh pr edit "$n" -R "$REPO" --add-label "$REVIEW_REQUEST_LABEL" \
            || log "#$n could not be labelled $REVIEW_REQUEST_LABEL; retried next tick"
        fi ;;
    esac
    continue
  fi

  if [ "$pr_behind" -eq 1 ]; then
    # Update first, unarmed, and arm the updated head only once it has been
    # re-validated (approval fingerprint, required checks) on a later tick. The
    # PR keeps its place meanwhile: the tick stops here. Arming first and
    # updating after would leave auto-merge on across a head nothing has
    # checked, and `review` is not branch-protected. GitHub's own updater was
    # no help anyway: it acted for 1 of 16 queue arms on 2026-09-27.
    mark_evaluated "$n"
    log "#$n updating before arming (head of queue)"
    update_pr_branch "$n" "$head" || log "#$n update failed; retried next tick"
    exit 0
  fi

  # Re-read live state just before arming: the tick's snapshot is minutes
  # old, and an operator arm (ship.sh --auto-merge labels, then arms) may have
  # started since. Any arm on the base, or a fresh operator-armed label, and
  # this tick arms nothing.
  live=$(gh pr list -R "$REPO" --state open --limit 500 --base "$BASE" \
    --json number,autoMergeRequest,labels,body) || { log "could not re-read the open PRs; nothing armed"; exit 0; }
  # PRs this tick just disarmed can still read as armed for a moment.
  if other=$(jq -r --arg skip "$disarmed" '[.[] | select(.autoMergeRequest != null)
                 | select(.number as $x | $skip | contains(" \($x) ") | not) | .number] | first // empty' <<<"$live") \
     && [ -n "$other" ]; then
    log "#$other was armed since this tick began; nothing armed"
    exit 0
  fi
  # A hold put on since the tick began counts as one that was there.
  live_pr=$(jq -c --argjson n "$n" '.[] | select(.number == $n)' <<<"$live")
  if [ -z "$live_pr" ]; then
    log "#$n is no longer open on $BASE; not armed"
    continue
  fi
  if held_by=$(held "$live_pr"); then
    log "#$n was labelled $held_by since this tick began; not armed"
    continue
  fi
  # Recheck capability classification on the live body: a PR edited from fix to
  # capability (or any body edit on a capability PR, which re-runs review-gate)
  # invalidates the snapshot's review check; require proof that review-gate
  # evaluated this exact live body under capability=1 before arming.
  if has_capability_classification "$live_pr"; then
    if ! has_capability_classification "$pr"; then
      log "#$n became classified as capability since this tick began; deferring arming until fresh review check"
      continue
    fi
    if [ "$(jq -j '.body // ""' <<<"$live_pr" | shasum -a 256)" != "$(jq -j '.body // ""' <<<"$pr" | shasum -a 256)" ]; then
      log "#$n body changed on a capability PR since this tick began; deferring arming until fresh review check"
      continue
    fi
    if cap_why=$(capability_review_unverified "$n" "$head" "$live_pr"); then
      log "#$n $cap_why; not armed"
      continue
    fi
  fi
  # So does a veto: a delegated PR whose approval came off since the snapshot
  # could otherwise merge before the next tick disarms it.
  if [ -n "$delegated" ] && ! jq -e --argjson n "$n" --arg l "$LABEL" \
       'any(.[]; .number == $n and any(.labels[]?; .name == $l))' <<<"$live" >/dev/null; then
    log "#$n lost $LABEL since this tick began (a veto); not armed"
    continue
  fi
  # Likewise its stated effect: the gate read the snapshot's body, and an
  # edit since then that removed the line would otherwise go unseen.
  if [ -n "$delegated" ] && [ "$REQUIRE_EFFECT" = "1" ] && ! expected_effect "$(jq -c --argjson n "$n" '.[] | select(.number == $n)' <<<"$live")" >/dev/null; then
    log "#$n lost its Expected effect: line since this tick began; not armed"
    continue
  fi
  # And a veto that was undone: removing and re-adding the label inside the
  # tick leaves it present, but restarts any window. The window was judged
  # on the label time read earlier, so that time must still be the latest.
  if [ -n "$delegated" ]; then
    now_at=$(latest_label_time "$n") || now_at=""
    if [ -z "$now_at" ] || [ "$now_at" != "$labelled_at" ]; then
      log "#$n: its $LABEL label changed since this tick began (now ${now_at:-unreadable}, was $labelled_at); its veto window restarts; not armed"
      continue
    fi
  fi
  for m in $(jq -r --arg l "$OPERATOR_ARMED_LABEL" '.[] | select(any(.labels[]?; .name == $l)) | .number' <<<"$live"); do
    at=$(gh api --paginate "repos/$REPO/issues/$m/timeline" 2>/dev/null | jq -r --arg l "$OPERATOR_ARMED_LABEL" \
      '.[] | select(.event == "labeled" and .label.name == $l) | .created_at' | sort | tail -1) || at=""
    if [ -z "$at" ] || [ "$(minutes_since "$at")" -lt "${PR_QUEUE_OPERATOR_RESERVE_MIN:-10}" ]; then
      log "#$m was just labelled $OPERATOR_ARMED_LABEL; nothing armed"
      exit 0
    fi
  done

  # The PR data describes the base as it stood when the tick began; if master
  # has moved since, this PR may be BEHIND now. Leave it to the next tick.
  now_base=$(gh api "repos/$REPO/commits/$BASE" --jq .sha 2>/dev/null) || now_base=""
  if [ -z "$tick_base_sha" ] || [ "$now_base" != "$tick_base_sha" ]; then
    log "#$n: $BASE moved during this tick; nothing armed"
    exit 0
  fi

  log "#$n arming (head of queue)"
  mark_evaluated "$n"
  # The repo deletes merged branches itself, so no --delete-branch: gh would
  # also try to delete a local branch in whatever directory this runs from.
  # --match-head-commit: arm only the head the approval covers, so a push that
  # lands between this tick's read and the call is refused, not merged.
  merge_args=(gh pr merge "$n" -R "$REPO" --auto --squash)
  subject=$(squash_subject "$pr")
  [ -z "$subject" ] || merge_args+=(--subject "$subject")
  signature=$(squash_signature "$pr")
  if [ -n "$signature" ]; then
    # 250 is the API's ceiling: a longer branch cannot be listed in full. Fall
    # back to GitHub's default body rather than hold the queue on this PR; the
    # arm is still recorded with the signature, so it is not re-armed in a loop.
    if commits=$(gh api --paginate "repos/$REPO/pulls/$n/commits?per_page=100" 2>/dev/null | jq -s 'add // []') \
       && [ "$(jq length <<<"$commits")" -lt 250 ]; then
      merge_args+=(--body "$(squash_body "$commits" "$signature")")
    else
      log "#$n: its commits could not be listed in full; arming with GitHub's default squash body, without the signature"
    fi
  fi
  merge_args+=(--match-head-commit "$head")
  arm_rc=0
  arm_out=$(act "${merge_args[@]}" 2>&1) || arm_rc=$?
  [ -z "$arm_out" ] || printf '%s\n' "$arm_out"
  if [ "$arm_rc" -eq 0 ]; then
    clear_refused_arms "$n"
    clear_failed_arms "$n"
    # Unrecorded, the arm could not be withdrawn by removing the label later.
    if ! record_arm "$n" "$subject" "$signature"; then
      log "#$n armed, but the arm could not be recorded ($ARMS_FILE); disarming"
      act gh pr merge "$n" -R "$REPO" --disable-auto || log "#$n disarm failed too; disarm it by hand"
    fi
  elif [ -n "$ARM_REFUSAL_EXIT" ] && [ "$arm_rc" -eq "$ARM_REFUSAL_EXIT" ]; then
    clear_failed_arms "$n"
    # The wrapper refused before calling GitHub, so nothing was armed and the
    # next PR may safely be considered once this head has been refused often
    # enough. The arm is tried again every tick, so a check that recovers
    # (a re-run, a late finish) lets this PR arm with no one clearing anything.
    if ! record_refused_arm "$n" "$head"; then
      log "#$n arm refused before reaching GitHub, and the refusal could not be recorded ($ARM_REFUSALS_FILE); nothing else armed this tick"
      exit 0
    fi
    refusals=$(refused_arms "$n" "$head")
    absent=""
    if [ "$refusals" -ge "$ARM_ABSENT_CHECK_NOTICE_TICKS" ] \
       && [ "$(q 'pending | map(select((.conclusion // "") == "")) | length' <<<"$pr")" -eq 0 ]; then
      absent=$(absent_required_checks "$head")
      absent_list="${absent//$'\n'/, }"
      [ -z "$absent" ] || log "#$n: required checks never started on ${head:0:8}: $absent_list"
    fi
    if [ "$refusals" -ge "$ARM_REFUSAL_TICKS" ]; then
      log "#$n arm refused before reaching GitHub ($refusals times on ${head:0:8}); no longer holding the queue, trying the next PR"
      if [ -n "$absent" ]; then
        notify "$n" arm-refused "$head" "not armed: the queue's pre-arm checks have refused this head $refusals times, so the PRs behind it are no longer held. The $(absent_checks_notice "$absent") The queue tries this PR again on every tick." required-check-absent
        record_observation "$pr" queued needs_owner required-check-absent "not armed: required checks never started on head ${head:0:8} ($refusals refusals): $absent_list" "$last_act"
      else
        notify "$n" arm-refused "$head" "not armed: the queue's pre-arm checks have refused this head $refusals times, so the PRs behind it are no longer held. Let running checks finish. If a finished job still appears pending or failed, inspect its result before retrying it. The queue tries this PR again on every tick."
        record_observation "$pr" queued automation_broken arm-refused "not armed: pre-arm checks refused head ${head:0:8} ($refusals times)" "$last_act"
      fi
      continue
    fi
    if [ -n "$absent" ]; then
      # Still holding the queue (a check may yet start), but say why now
      # rather than after an hour. notify posts once per head.
      notify "$n" required-check-absent "$head" "not armed: the $(absent_checks_notice "$absent")"
      record_observation "$pr" queued needs_owner required-check-absent "not armed: required checks never started on head ${head:0:8}: $absent_list" "$last_act"
    fi
    log "#$n arm refused before reaching GitHub ($refusals of $ARM_REFUSAL_TICKS on ${head:0:8}); nothing else armed this tick"
  else
    clear_refused_arms "$n"
    if [ "$arm_rc" -eq 3 ] && grep -qF '[pr-queue] base updated' <<<"$arm_out"; then
      log "#$n arm failed (base updated); nothing else armed this tick"
      exit 0
    fi
    if [ "$arm_rc" -eq 2 ] && grep -qF '[pr-queue] refused:' <<<"$arm_out"; then
      log "#$n arm failed (wrapper pre-arm error); nothing else armed this tick"
      exit 0
    fi
    if ! record_failed_arm "$n" "$head"; then
      log "#$n arm failed, and the failure could not be recorded ($ARM_FAILURES_FILE); nothing else armed this tick"
      exit 0
    fi
    failures=$(failed_arms "$n" "$head")
    arm_reason=$(tr '\n`' " '" <<<"$arm_out" | sed -E 's/[[:space:]]+/ /g; s/^ //; s/ $//' | cut -c1-240)
    if [ "$failures" -ge "$ARM_FAILURE_TICKS" ]; then
      log "#$n arm failed ($failures times on ${head:0:8}); no longer holding the queue, trying the next PR${arm_reason:+: $arm_reason}"
      notify "$n" arm-failed "$head" "not armed: \`gh pr merge\` failed $failures times on this head, so the PRs behind it are no longer held.${arm_reason:+ GitHub reported: \`$arm_reason\`.} Clear the block or merge by hand; the queue tries this PR again on every tick."
      record_observation "$pr" queued automation_broken arm-failed "not armed: arm failed $failures times on head ${head:0:8}${arm_reason:+ ($arm_reason)}" "$last_act"
      continue
    fi
    log "#$n arm failed ($failures of $ARM_FAILURE_TICKS on ${head:0:8}); nothing else armed this tick${arm_reason:+: $arm_reason}"
  fi
  # Stop either way. After a failed call we cannot tell whether GitHub armed
  # it, and the next tick reads the real state.
  exit 0
done < <(sort <<<"$ordered")
TICK_QUEUE_WALKED=1

exit 0
