#!/usr/bin/env bash
# pre-push-local.sh — fast diff-aware pre-push hook for unitares
#
# 1. Peels pushed <lsha>^{commit} and fails closed unless pushed ref(s) match
#    checked-out HEAD on a clean working tree (or are refs/tags/* on an ancestor
#    of origin/master, which skip with 0 changed paths). A push of only
#    refs/wip-backup/v2/ recovery snapshots has nothing to validate.
# 2. Runs path-scoped scripts/dev/preflight.py (<2s on non-tool-surface diffs)
# 3. Skips pytest smoke suite on docs-only pushes
# 4. Skips pytest smoke suite on valid test-cache hit for the clean HEAD tree
# 5. Otherwise runs smoke tests only on explicit smoke-marked files (no 1,110-file scan)

set -uo pipefail

PROJECT_ROOT="$(git rev-parse --show-toplevel)"
cd "$PROJECT_ROOT" || exit 1

HAD_STDIN=false
STDIN=""
if [[ ! -t 0 ]]; then
    HAD_STDIN=true
    STDIN="$(cat)"
fi

HEAD_SHA="$(git rev-parse HEAD 2>/dev/null || echo "")"
HAS_NON_DELETE_REF=false
ONLY_MERGED_TAGS=true
BACKUP_REF='^refs/wip-backup/v2/(branches|worktrees)/[0-9a-f]{40,64}$'
if [[ "$HAD_STDIN" == true ]]; then
    if [[ -n "$STDIN" ]]; then
        KEPT=""
        while read -r lref lsha rref rsha; do
            [[ -n "${lsha:-}" ]] || continue
            # A recovery snapshot of unfinished work is by design not the
            # checked-out commit, and its ref is never a branch, tag or PR, so
            # there is no delivery to validate. It is left out here and out of
            # what preflight sees; any other ref in the push is still checked.
            if [[ "$rref" =~ $BACKUP_REF ]]; then
                continue
            fi
            KEPT+="$lref $lsha $rref $rsha"$'\n'
            if [[ "$lsha" =~ ^0+$ ]]; then
                continue
            fi
            HAS_NON_DELETE_REF=true
            peeled_sha="$(git rev-parse --verify --quiet "${lsha}^{commit}" 2>/dev/null || echo "")"
            if [[ -z "$peeled_sha" ]]; then
                echo "❌ Pre-push refused: pushed ref $lref ($lsha) does not resolve to a valid commit." >&2
                exit 1
            fi
            if [[ "$lref" == refs/tags/* ]]; then
                if git merge-base --is-ancestor "$peeled_sha" origin/master 2>/dev/null; then
                    continue
                elif [[ -n "$HEAD_SHA" && "$peeled_sha" == "$HEAD_SHA" ]]; then
                    ONLY_MERGED_TAGS=false
                else
                    echo "❌ Pre-push refused: pushed ref $lref ($lsha -> $peeled_sha) differs from checked-out HEAD (${HEAD_SHA:-unborn}) and is not an ancestor of origin/master. Check out the commit being pushed (or use git push --no-verify if intentional) so preflight and smoke tests validate the exact pushed tree." >&2
                    exit 1
                fi
            else
                ONLY_MERGED_TAGS=false
                if [[ -z "$HEAD_SHA" || "$peeled_sha" != "$HEAD_SHA" ]]; then
                    echo "❌ Pre-push refused: pushed ref $lref ($lsha) differs from checked-out HEAD (${HEAD_SHA:-unborn}). Check out the commit being pushed (or use git push --no-verify if intentional) so preflight and smoke tests validate the exact pushed tree." >&2
                    exit 1
                fi
            fi
        done <<< "$STDIN"
        STDIN="$KEPT"
    fi
    # Only deletions, recovery snapshots or no refs: nothing to validate.
    if [[ "$HAS_NON_DELETE_REF" == false ]]; then
        exit 0
    fi
else
    ONLY_MERGED_TAGS=false
    if [[ -z "$HEAD_SHA" ]]; then
        echo "❌ Pre-push refused: cannot resolve checked-out HEAD." >&2
        exit 1
    fi
fi

# Pushing only release/SDK tags pointing at already-merged origin/master commits:
# 0 unmerged changed paths, skip working-tree preflight & smoke tests cleanly.
if [[ "$ONLY_MERGED_TAGS" == true ]]; then
    echo "⚡ Pre-push: tag(s) target origin/master ancestor (0 changed paths) — skipping preflight and smoke suite"
    exit 0
fi

if ! DIRTY="$(git status --porcelain --untracked-files=normal 2>/dev/null)"; then
    echo "❌ Pre-push refused: working tree status check failed. Commit or stash changes before pushing so preflight and smoke tests validate the exact pushed commit." >&2
    exit 1
fi
if [[ -n "$DIRTY" ]]; then
    DIRTY_PREVIEW="$(printf '%s\n' "$DIRTY" | sed 's/^[[:space:]]*//' | head -n 5 | paste -sd ';' - | sed 's/;/; /g')"
    echo "❌ Pre-push refused: working tree has uncommitted or untracked changes ($DIRTY_PREVIEW). Commit or stash them before pushing so preflight and smoke tests validate the exact pushed commit." >&2
    exit 1
fi

_usable() {
    "$1" -c 'import sys, importlib.util as u; sys.exit(0 if sys.version_info >= (3, 14) and u.find_spec("pytest") else 1)' 2>/dev/null
}

COMMON_ROOT="$(cd "$(git rev-parse --git-common-dir)/.." 2>/dev/null && pwd || true)"
PY=""
# Check UNITARES_PYTHON, worktree/main .venv, and every python3.14/python3 on PATH.
for candidate in "${UNITARES_PYTHON:-}" "$PROJECT_ROOT/.venv/bin/python" "${COMMON_ROOT:+$COMMON_ROOT/.venv/bin/python}" $(type -ap python3.14 python3 2>/dev/null); do
    [[ -n "$candidate" ]] || continue
    if _usable "$candidate"; then
        PY="$candidate"
        break
    fi
done

if [[ -z "$PY" ]]; then
    echo "❌ Pre-push: no Python >= 3.14 with pytest found (tried UNITARES_PYTHON, .venv, every python3.14/python3 on PATH)."
    echo "   Set UNITARES_PYTHON=/path/to/python3.14 and push again."
    exit 1
fi

# Step 1: Fast path-scoped preflight checks against pushed commit(s) (blocking on failure)
if [[ "$HAD_STDIN" == true ]]; then
    if ! "$PY" scripts/dev/preflight.py --stdin-pre-push <<< "$STDIN"; then
        echo ""
        echo "❌ Pre-push blocked by preflight checks."
        exit 1
    fi
else
    if ! "$PY" scripts/dev/preflight.py; then
        echo ""
        echo "❌ Pre-push blocked by preflight checks."
        exit 1
    fi
fi

# Step 2: Docs-only fast exit
if [[ "$HAD_STDIN" == true ]]; then
    if "$PY" scripts/dev/preflight.py --docs-only-query --stdin-pre-push <<< "$STDIN"; then
        echo "⚡ Pre-push: docs-only diff — skipping pytest smoke suite"
        exit 0
    fi
else
    if "$PY" scripts/dev/preflight.py --docs-only-query; then
        echo "⚡ Pre-push: docs-only diff — skipping pytest smoke suite"
        exit 0
    fi
fi

# Step 3: Tree-hash test-cache fast exit (working tree is verified clean at HEAD)
if UNITARES_PYTHON="${UNITARES_PYTHON:-$PY}" ./scripts/dev/test-cache.sh --has-pass || ./scripts/dev/test-cache.sh --has-pass; then
    echo "⚡ Pre-push: test-cache hit for current tree — skipping pytest smoke suite"
    exit 0
fi

# Step 4: Targeted smoke tests (explicit files only, avoiding 1,110-file collection)
SMOKE_FILES=()
while IFS= read -r smoke_file; do
    [[ -n "$smoke_file" ]] && SMOKE_FILES+=("$smoke_file")
done < <(git grep -l 'mark\.smoke' -- tests/ 2>/dev/null || true)

if [[ ${#SMOKE_FILES[@]} -eq 0 ]]; then
    SMOKE_FILES=("tests/smoke_test.py")
fi

echo ""
echo "🧪 Pre-push: Running smoke tests (${#SMOKE_FILES[@]} file(s)) with $("$PY" -c 'import sys; print(sys.executable, sys.version.split()[0])')..."
echo ""

RESULT=$("$PY" -m pytest "${SMOKE_FILES[@]}" \
    -m smoke --no-cov \
    -q --tb=short \
    2>&1)
RC=$?

if [[ "$RC" -ne 0 ]]; then
    echo "$RESULT" | grep -E "^(FAILED|ERROR|E |=)" | tail -25
    [[ "$RC" -eq 5 ]] && echo "$RESULT" | tail -3
    echo ""
    echo "❌ Smoke tests did not pass (pytest exit $RC). Push blocked."
    echo "   Fix failing tests before pushing."
    echo "   To bypass (not recommended): git push --no-verify"
    exit 1
fi

SUMMARY=$(echo "$RESULT" | tail -1)
echo "✅ $SUMMARY"
