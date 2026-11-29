#!/bin/bash
# Install git hooks for unitares
# Override project root via UNITARES_ROOT env var; otherwise auto-derived.

FORCE=false
if [ "${1:-}" = "--force" ]; then
    FORCE=true
fi

PROJECT_DIR="${UNITARES_ROOT:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
cd "$PROJECT_DIR" || exit 1

echo "🪝 Installing Git Hooks"
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
echo ""

# Check if .git exists (directory in main checkout, file in linked worktree)
if [ ! -e ".git" ]; then
    echo "❌ Error: Not a git repository"
    echo "   Run 'git init' first"
    exit 1
fi

COMMON_DIR="$(git rev-parse --git-common-dir 2>/dev/null || echo ".git")"
COMMON_ABS="$(cd "$COMMON_DIR" && pwd -P)"
HOOKS_DIR="$COMMON_ABS/hooks"

CUSTOM_HOOKS="$(git config --get core.hooksPath || true)"
if [ -n "$CUSTOM_HOOKS" ]; then
    EXPANDED_HOOKS="${CUSTOM_HOOKS/#\~/$HOME}"
    if [ -d "$EXPANDED_HOOKS" ]; then
        RESOLVED_CUSTOM="$(cd "$EXPANDED_HOOKS" && pwd -P)"
    elif [ -d "$(dirname "$EXPANDED_HOOKS")" ]; then
        RESOLVED_CUSTOM="$(cd "$(dirname "$EXPANDED_HOOKS")" && pwd -P)/$(basename "$EXPANDED_HOOKS")"
    else
        RESOLVED_CUSTOM="$EXPANDED_HOOKS"
    fi
    if [ "${RESOLVED_CUSTOM%/}" != "$HOOKS_DIR" ]; then
        echo "❌ Error: git core.hooksPath is configured to '$CUSTOM_HOOKS'" >&2
        echo "   core.hooksPath overrides $HOOKS_DIR, so hooks installed into .git/hooks would never run." >&2
        echo "   Unset core.hooksPath or point it at '$HOOKS_DIR' before running install_git_hooks.sh." >&2
        exit 1
    fi
fi

mkdir -p "$HOOKS_DIR"

# Install pre-commit hook
if [ -f "$HOOKS_DIR/pre-commit" ] && ! cmp -s scripts/git-hooks/pre-commit-combined "$HOOKS_DIR/pre-commit"; then
    echo "⚠️  Existing pre-commit hook found"
    if [ "$FORCE" = true ]; then
        :
    elif [ ! -t 0 ]; then
        echo "   ❌ Non-interactive shell: refusing to overwrite existing hook (pass --force to replace)"
        exit 1
    else
        read -p "Backup and replace? [y/N] " -n 1 -r
        echo ""
        if [[ ! $REPLY =~ ^[Yy]$ ]]; then
            echo "   ❌ Installation cancelled"
            exit 1
        fi
    fi
    mv "$HOOKS_DIR/pre-commit" "$HOOKS_DIR/pre-commit.backup.$(date +%Y%m%d_%H%M%S)"
    echo "   ✅ Backed up existing pre-commit hook"
fi

# Copy and make executable
cp scripts/git-hooks/pre-commit-combined "$HOOKS_DIR/pre-commit"
chmod +x "$HOOKS_DIR/pre-commit"
echo "✅ Pre-commit hook installed"

# Install pre-push hook wrapper (chains cleanly with fleet-ops pre-push stub;
# avoids self-name tokens so ~/scripts/git-hooks/install.sh can relocate it cleanly)
if [ -f "$HOOKS_DIR/pre-push" ] && grep -q "fleet-ops pre-push stub" "$HOOKS_DIR/pre-push" 2>/dev/null; then
    PRE_PUSH_TARGET="$HOOKS_DIR/pre-push.local"
else
    PRE_PUSH_TARGET="$HOOKS_DIR/pre-push"
fi

if [ -f "$PRE_PUSH_TARGET" ] && ! grep -q "scripts/git-hooks/pre-push-local.sh" "$PRE_PUSH_TARGET" 2>/dev/null; then
    echo "⚠️  Existing $( [ "$PRE_PUSH_TARGET" = "$HOOKS_DIR/pre-push.local" ] && echo "pre-push.local" || echo "pre-push" ) hook found"
    if [ "$FORCE" = true ]; then
        :
    elif [ ! -t 0 ]; then
        echo "   ❌ Non-interactive shell: refusing to overwrite existing hook (pass --force to replace)"
        exit 1
    else
        read -p "Backup and replace? [y/N] " -n 1 -r
        echo ""
        if [[ ! $REPLY =~ ^[Yy]$ ]]; then
            echo "   ❌ Installation cancelled"
            exit 1
        fi
    fi
    mv "$PRE_PUSH_TARGET" "${PRE_PUSH_TARGET}.backup.$(date +%Y%m%d_%H%M%S)"
    echo "   ✅ Backed up existing pre-push hook"
fi

cat > "$PRE_PUSH_TARGET" <<'EOF'
#!/bin/bash
# Installed by scripts/ops/install_git_hooks.sh — delegates to tracked pre-push hook.
TARGET_HOOK="$(git rev-parse --show-toplevel)/scripts/git-hooks/pre-push-local.sh"
[ -x "$TARGET_HOOK" ] && exec "$TARGET_HOOK" "$@"
exit 0
EOF
chmod +x "$PRE_PUSH_TARGET"
echo "✅ Pre-push hook wrapper installed ($PRE_PUSH_TARGET)"
echo ""
echo "Hook functionality:"
echo "  • Warns when new scripts are added to scripts/"
echo "  • Checks markdown placement heuristics"
echo "  • Validates markdown formatting (warning-only)"
echo "  • Auto-updates generated tool docs when handlers change"
echo ""
echo "To test:"
echo "  1. Create a test script: touch scripts/test_script.sh"
echo "  2. Try to commit it: git add scripts/test_script.sh && git commit -m 'test'"
echo "  3. Hook should warn and ask for confirmation"
echo ""
echo "━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━"
