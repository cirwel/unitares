#!/usr/bin/env bash
# test-cache.sh — tree-hash pytest cache
#
# Hashes tracked repo inputs plus untracked files under pytest-relevant paths.
# If tests already passed against this exact input state, prints
# the cached summary and exits 0 without re-running pytest.
#
# Usage:
#   ./scripts/dev/test-cache.sh              # default: pytest tests/ agents/ -q --tb=short -x
#   ./scripts/dev/test-cache.sh --quick      # same gate without coverage instrumentation
#   ./scripts/dev/test-cache.sh --staged     # hash staged commit candidate
#   ./scripts/dev/test-cache.sh --fresh      # ignore cache, force run
#   ./scripts/dev/test-cache.sh --has-pass   # exit 0 if valid pass cache exists (coverage or quick), else 1
#   ./scripts/dev/test-cache.sh -- -k "test_foo"  # extra pytest args after --

set -euo pipefail

# Portable mtime in epoch seconds (macOS `stat -f` is not GNU `stat -c`)
_cache_mtime() {
  python3 -c 'import os, sys; print(int(os.path.getmtime(sys.argv[1])))' "$1"
}

CACHE_DIR=".test-cache"
CACHE_VERSION="v4"
CACHE_FORMAT="test-cache-result-v1"
PROJECT_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
cd "$PROJECT_ROOT"

# --- parse args ---
FRESH=false
STAGED=false
QUICK=false
HAS_PASS=false
PYTEST_EXTRA=()
while [[ $# -gt 0 ]]; do
    case "$1" in
        --fresh)    FRESH=true; shift ;;
        --staged)   STAGED=true; shift ;;
        --quick)    QUICK=true; shift ;;
        --has-pass) HAS_PASS=true; shift ;;
        --)         shift; PYTEST_EXTRA=("$@"); break ;;
        *)          PYTEST_EXTRA+=("$1"); shift ;;
    esac
done

TRACKED_HASH_PATHS=(".")
UNTRACKED_HASH_PATHS=(
    "src"
    "tests"
    "agents"
    "governance_core"
    "db"
    "scripts"
    "config"
    "commands"
    "docs"
    "dashboard"
    "elixir"
    "skills"
    "pyproject.toml"
    "requirements*.txt"
    "VERSION"
    "AGENTS.md"
    "CLAUDE.md"
    "docs/guides/CODEX_START.md"
    "README.md"
    ".github/CONTRIBUTING.md"
    ".github/SECURITY.md"
    "Makefile"
    "Dockerfile"
    "docker-compose.yml"
)

_hash_worktree_inputs() {
    python3 - <<'PY'
import hashlib
import subprocess

tracked_proc = subprocess.run(
    ["git", "ls-files", "-z", "--", "."],
    check=True,
    stdout=subprocess.PIPE,
)
untracked_patterns = [
    "src",
    "tests",
    "agents",
    "governance_core",
    "db",
    "scripts",
    "config",
    "commands",
    "docs",
    "dashboard",
    "elixir",
    "skills",
    "pyproject.toml",
    "requirements*.txt",
    "VERSION",
    "AGENTS.md",
    "CLAUDE.md",
    "docs/guides/CODEX_START.md",
    "README.md",
    ".github/CONTRIBUTING.md",
    ".github/SECURITY.md",
    "Makefile",
    "Dockerfile",
    "docker-compose.yml",
]
untracked_proc = subprocess.run(
    ["git", "ls-files", "-z", "--others", "--exclude-standard", "--", *untracked_patterns],
    check=True,
    stdout=subprocess.PIPE,
)
paths = sorted(
    {
        p.decode("utf-8", "surrogateescape")
        for p in tracked_proc.stdout.split(b"\0") + untracked_proc.stdout.split(b"\0")
        if p
    }
)
h = hashlib.sha256()
h.update(b"worktree-inputs-v2\0")
for path in paths:
    h.update(path.encode("utf-8", "surrogateescape"))
    h.update(b"\0")
    try:
        with open(path, "rb") as fh:
            h.update(fh.read())
    except FileNotFoundError:
        h.update(b"<deleted>")
    h.update(b"\0")
print(h.hexdigest())
PY
}

_hash_staged_inputs() {
    python3 - <<'PY'
import hashlib
import subprocess

proc = subprocess.run(
    ["git", "ls-files", "-s", "-z", "--", "."],
    check=True,
    stdout=subprocess.PIPE,
)
records = sorted(r for r in proc.stdout.split(b"\0") if r)
h = hashlib.sha256()
h.update(b"staged-inputs-v2\0")
for record in records:
    h.update(record)
    h.update(b"\0")
print(h.hexdigest())
PY
}

_hash_runtime() {
    "$PYTHON" - <<'PY'
import hashlib
import importlib.metadata
import os
import platform
import sys

packages = [
    "pytest",
    "pytest-cov",
    "coverage",
    "pytest-asyncio",
    "hypothesis",
]
env_names = [
    "COVERAGE_CORE",
    "PYTEST_ADDOPTS",
    "STRICT_IDENTITY_REQUIRED",
    "UNITARES_KNOWLEDGE_BACKEND",
    "UNITARES_DB_URL",
    "DATABASE_URL",
    "REDIS_URL",
]

h = hashlib.sha256()
h.update(b"runtime-v1\0")
h.update(sys.executable.encode("utf-8", "surrogateescape"))
h.update(b"\0")
h.update(platform.python_version().encode("utf-8"))
h.update(b"\0")
for package in packages:
    try:
        version = importlib.metadata.version(package)
    except importlib.metadata.PackageNotFoundError:
        version = "<missing>"
    h.update(f"{package}={version}".encode("utf-8"))
    h.update(b"\0")
for name in env_names:
    h.update(f"{name}={os.environ.get(name, '')}".encode("utf-8", "surrogateescape"))
    h.update(b"\0")
print(h.hexdigest())
PY
}

_hash_pytest_args() {
    python3 - "$@" <<'PY'
import hashlib
import sys

h = hashlib.sha256()
for arg in sys.argv[1:]:
    h.update(arg.encode("utf-8", "surrogateescape"))
    h.update(b"\0")
print(h.hexdigest())
PY
}

_print_staged_dirty_inputs() {
    git diff --name-only -- "${TRACKED_HASH_PATHS[@]}"
    git ls-files --others --exclude-standard -- "${UNTRACKED_HASH_PATHS[@]}"
}

ORIG_COVERAGE_CORE="${COVERAGE_CORE:-}"
ORIG_COVERAGE_CORE_SET=false
if [[ -n "${COVERAGE_CORE+x}" ]]; then
    ORIG_COVERAGE_CORE_SET=true
fi

PYTHON="${UNITARES_PYTHON:-python3}"

_valid_cache_file() {
    [[ -f "$1" ]] || return 1
    local first_line=""
    IFS= read -r first_line < "$1" || true
    [[ "$first_line" == "$CACHE_FORMAT" ]]
}

_print_cache_file() {
    { IFS= read -r _format_line || true; cat; } < "$1"
}

HASH_MODE="worktree"
PYTEST_ARGS_HASH=$(_hash_pytest_args ${PYTEST_EXTRA[@]+"${PYTEST_EXTRA[@]}"})

if [[ "$HAS_PASS" == true ]]; then
    if [[ "$STAGED" == true ]]; then
        HASH_MODE="staged"
        if [[ -n "$(_print_staged_dirty_inputs)" ]]; then
            exit 1
        fi
        TREE_HASH=$(_hash_staged_inputs)
    else
        TREE_HASH=$(_hash_worktree_inputs)
    fi
    for candidate_profile in coverage quick; do
        if [[ "$candidate_profile" == "coverage" ]]; then
            export COVERAGE_CORE="${ORIG_COVERAGE_CORE:-sysmon}"
        else
            if [[ "$ORIG_COVERAGE_CORE_SET" == true ]]; then
                export COVERAGE_CORE="$ORIG_COVERAGE_CORE"
            else
                unset COVERAGE_CORE
            fi
        fi
        CANDIDATE_RT=$(_hash_runtime)
        CANDIDATE_KEY=$(printf '%s\0%s\0%s\0%s\0%s\0%s\0' \
            "$CACHE_VERSION" "$HASH_MODE" "$candidate_profile" "$TREE_HASH" "$PYTEST_ARGS_HASH" "$CANDIDATE_RT" \
            | shasum -a 256 | cut -d' ' -f1)
        CANDIDATE_FILE="$CACHE_DIR/$CANDIDATE_KEY"
        if _valid_cache_file "$CANDIDATE_FILE"; then
            AGE_SECS=$(( $(date +%s) - $(_cache_mtime "$CANDIDATE_FILE") ))
            AGE_MIN=$(( AGE_SECS / 60 ))
            echo "[test-cache] HIT — $HASH_MODE inputs $TREE_HASH profile $candidate_profile runtime $CANDIDATE_RT (cached ${AGE_MIN}m ago)"
            exit 0
        fi
    done
    exit 1
fi

# Resolve the coverage default before hashing or accepting a cached result.
# Unset/empty and explicit sysmon select the same run; selecting ctrace must
# run that core rather than replaying a cached sysmon success (#2101 review).
if [[ "$QUICK" == false ]]; then
    export COVERAGE_CORE="${ORIG_COVERAGE_CORE:-sysmon}"
fi

RUNTIME_HASH=$(_hash_runtime)

TEST_PROFILE="coverage"
if [[ "$QUICK" == true ]]; then
    TEST_PROFILE="quick"
fi

_refresh_cache_identity() {
    local dirty_inputs=""
    if [[ "$STAGED" == true ]]; then
        HASH_MODE="staged"
        dirty_inputs=$(_print_staged_dirty_inputs)
        if [[ -n "$dirty_inputs" ]]; then
            echo "[test-cache] --staged refused: unstaged or untracked files would affect pytest:" >&2
            echo "$dirty_inputs" >&2
            echo "[test-cache] stash them, stage them, or use a clean worktree before validating the staged tree." >&2
            exit 4
        fi
        TREE_HASH=$(_hash_staged_inputs)
    else
        TREE_HASH=$(_hash_worktree_inputs)
    fi

    CACHE_KEY=$(printf '%s\0%s\0%s\0%s\0%s\0%s\0' "$CACHE_VERSION" "$HASH_MODE" "$TEST_PROFILE" "$TREE_HASH" "$PYTEST_ARGS_HASH" "$RUNTIME_HASH" | shasum -a 256 | cut -d' ' -f1)
    CACHE_FILE="$CACHE_DIR/$CACHE_KEY"
    CACHE_LABEL="$HASH_MODE inputs $TREE_HASH profile $TEST_PROFILE runtime $RUNTIME_HASH"
    if [[ ${#PYTEST_EXTRA[@]} -gt 0 ]]; then
        CACHE_LABEL="$CACHE_LABEL args $PYTEST_ARGS_HASH"
    fi
}

# Compute once for the lock-free cache-hit path. The identity is recomputed
# after acquiring the lock because callers are allowed to keep editing while
# another worktree's pytest run holds the global lock.
_refresh_cache_identity

# --- cache hit (fast path, no lock) ---
if [[ "$FRESH" == false ]] && _valid_cache_file "$CACHE_FILE"; then
    AGE_SECS=$(( $(date +%s) - $(_cache_mtime "$CACHE_FILE") ))
    AGE_MIN=$(( AGE_SECS / 60 ))
    echo "[test-cache] HIT — $CACHE_LABEL (cached ${AGE_MIN}m ago)"
    _print_cache_file "$CACHE_FILE"
    exit 0
fi

# --- acquire cross-invocation lock before running pytest ---
#
# Without this, two concurrent test-cache.sh callers (pre-commit hook
# firing while an agent's auto-test hook has already started a run, or
# two agents hitting the script from different sessions) both enter the
# miss path and spawn parallel pytests that hammer Postgres/Redis and
# leave ghost/zombie children. macOS has no native flock(1); use atomic
# mkdir as the lock primitive and record the holder PID so stale locks
# from killed holders can be reclaimed.
LOCK_DIR="${UNITARES_TEST_CACHE_LOCK_DIR:-/tmp/unitares-test-cache.lock}"
LOCK_HOLDER="$LOCK_DIR/holder.pid"
LOCK_WAIT_MAX=600   # seconds
LOCK_WAITED=0
while ! mkdir "$LOCK_DIR" 2>/dev/null; do
    HOLDER_PID="$(cat "$LOCK_HOLDER" 2>/dev/null || echo "")"
    if [[ -n "$HOLDER_PID" ]] && ! kill -0 "$HOLDER_PID" 2>/dev/null; then
        echo "[test-cache] reclaiming stale lock from dead pid $HOLDER_PID"
        rm -rf "$LOCK_DIR"
        continue
    fi
    if [[ "$LOCK_WAITED" -eq 0 ]]; then
        echo "[test-cache] waiting for pytest lock (held by pid ${HOLDER_PID:-?})..."
    fi
    sleep 2
    LOCK_WAITED=$(( LOCK_WAITED + 2 ))
    if [[ "$LOCK_WAITED" -ge "$LOCK_WAIT_MAX" ]]; then
        echo "[test-cache] gave up waiting for lock after ${LOCK_WAIT_MAX}s — exiting 3" >&2
        exit 3
    fi
done
echo "$$" > "$LOCK_HOLDER"
TMPOUT=""

_cleanup_test_cache() {
    if [[ -n "${TMPOUT:-}" ]]; then
        rm -f "$TMPOUT"
    fi
    rm -rf "$LOCK_DIR"
}

_interrupt_test_cache() {
    local signal_name="$1"
    local exit_code="$2"
    trap - INT TERM
    echo "[test-cache] INTERRUPTED ($signal_name) — not cached" >&2
    exit "$exit_code"
}

trap '_cleanup_test_cache' EXIT
trap '_interrupt_test_cache INT 130' INT
trap '_interrupt_test_cache TERM 143' TERM

# Inputs may have changed while this process waited for the global pytest lock.
# Rehash before either accepting a cache hit or publishing a new result so a
# later tree can never be cached under the earlier tree's key.
PRE_LOCK_TREE_HASH="$TREE_HASH"
_refresh_cache_identity
if [[ "$TREE_HASH" != "$PRE_LOCK_TREE_HASH" ]]; then
    echo "[test-cache] inputs changed while waiting; using post-lock hash $TREE_HASH"
fi

# --- double-check cache now that we hold the lock ---
# The holder ahead of us may have just populated the cache for this
# tree hash; skip pytest if so.
if [[ "$FRESH" == false ]] && _valid_cache_file "$CACHE_FILE"; then
    AGE_SECS=$(( $(date +%s) - $(_cache_mtime "$CACHE_FILE") ))
    AGE_MIN=$(( AGE_SECS / 60 ))
    echo "[test-cache] HIT (post-lock) — $CACHE_LABEL (cached ${AGE_MIN}m ago)"
    _print_cache_file "$CACHE_FILE"
    exit 0
fi

# --- cache miss: run pytest ---
mkdir -p "$CACHE_DIR"
echo "[test-cache] MISS — $CACHE_LABEL, running pytest..."

if [[ "$QUICK" == true ]]; then
    PYTEST_CMD=("$PYTHON" -m pytest tests/ agents/ -q --tb=short -x \
        ${PYTEST_EXTRA[@]+"${PYTEST_EXTRA[@]}"})
else
    # The selected core and coverage.py version are part of the runtime hash.
    # See docs/operations/ci-coverage-validation.md for the measured speedup
    # and the limits of the coverage comparison. An operator export wins.
    PYTEST_CMD=("$PYTHON" -m pytest tests/ agents/ -q --tb=short -x \
        --cov=src --cov=agents/sdk/src/unitares_sdk --cov=agents \
        --cov-report=term-missing --cov-fail-under=75 \
        ${PYTEST_EXTRA[@]+"${PYTEST_EXTRA[@]}"})
fi
TMPOUT=$(mktemp)

# Replace the shell with the supervisor so SIGINT/SIGTERM cannot land between
# spawning the wrapper and recording its PID. The supervisor owns pytest,
# descendants, atomic cache publication, temporary files, and lock cleanup.
exec python3 "$PROJECT_ROOT/scripts/dev/test_cache_runner.py" \
    --output "$TMPOUT" \
    --cache-file "$CACHE_FILE" \
    --cache-format "$CACHE_FORMAT" \
    --cache-label "$CACHE_LABEL" \
    --lock-dir "$LOCK_DIR" \
    -- "${PYTEST_CMD[@]}"
