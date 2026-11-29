#!/usr/bin/env bash
# pre-push-local.sh — fast diff-aware pre-push hook for unitares
#
# 1. Runs path-scoped scripts/dev/preflight.py (<2s on non-tool-surface diffs,
#    materializing pushed commits via git archive when HEAD or working tree differs)
# 2. Skips pytest smoke suite on docs-only pushes
# 3. Skips pytest smoke suite on valid test-cache hit ONLY when working tree == pushed commit
# 4. Otherwise runs smoke tests only on explicit smoke-marked files (no 1,110-file scan)

set -uo pipefail

PROJECT_ROOT="$(git rev-parse --show-toplevel)"
cd "$PROJECT_ROOT" || exit 1

STDIN=""
if [[ ! -t 0 ]]; then
    STDIN="$(cat)"
fi

HEAD_SHA="$(git rev-parse HEAD 2>/dev/null || echo "")"
PUSHING_ONLY_HEAD=true
HAS_NON_DELETE_REF=false
if [[ -n "$STDIN" ]]; then
    while read -r _lref lsha _rref _rsha; do
        [[ -n "${lsha:-}" ]] || continue
        if [[ "$lsha" =~ ^0+$ ]]; then
            continue
        fi
        HAS_NON_DELETE_REF=true
        if [[ "$lsha" != "$HEAD_SHA" ]]; then
            PUSHING_ONLY_HEAD=false
        fi
    done <<< "$STDIN"
else
    HAS_NON_DELETE_REF=true
fi

# Pure remote deletion push: nothing to validate.
if [[ -n "$STDIN" && "$HAS_NON_DELETE_REF" == false ]]; then
    exit 0
fi

PORCELAIN="$(git status --porcelain --untracked-files=normal 2>/dev/null || echo "dirty")"
TREE_MATCHES_PUSH=false
if [[ "$PUSHING_ONLY_HEAD" == true && -z "$PORCELAIN" ]]; then
    TREE_MATCHES_PUSH=true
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
if ! "$PY" scripts/dev/preflight.py --stdin-pre-push <<< "$STDIN"; then
    echo ""
    echo "❌ Pre-push blocked by preflight checks."
    exit 1
fi

# Step 2: Docs-only fast exit
if "$PY" scripts/dev/preflight.py --docs-only-query --stdin-pre-push <<< "$STDIN"; then
    echo "⚡ Pre-push: docs-only diff — skipping pytest smoke suite"
    exit 0
fi

# Step 3: Tree-hash test-cache fast exit (trusted ONLY when working tree == pushed commit)
if [[ "$TREE_MATCHES_PUSH" == true ]]; then
    if UNITARES_PYTHON="${UNITARES_PYTHON:-$PY}" ./scripts/dev/test-cache.sh --has-pass || ./scripts/dev/test-cache.sh --has-pass; then
        echo "⚡ Pre-push: test-cache hit for current tree — skipping pytest smoke suite"
        exit 0
    fi
else
    if [[ "$PUSHING_ONLY_HEAD" == false ]]; then
        echo "ℹ️  Pre-push: pushed commit differs from checked-out HEAD — bypassing working-tree test-cache"
    else
        echo "ℹ️  Pre-push: working tree has uncommitted files — bypassing working-tree test-cache"
    fi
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
