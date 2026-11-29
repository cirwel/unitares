#!/usr/bin/env bash
# Rotate UNITARES BEAM launchd service logs by COPY-THEN-TRUNCATE.
#
# macOS newsyslog renames the log file and has no copytruncate option. launchd
# opens StandardOutPath/StandardErrorPath once and hands the fd to the child
# BEAM process, so a rename-based rotation leaves the running VM writing to an
# unlinked/renamed inode while the newly created log stays empty until restart.
#
# Truncating in place preserves the inode so launchd's held fd stays valid and
# writes continue into the same path. An atomic mkdir lock serializes runs per
# LOG_DIR. Each rotation copies into a .copying.* temp file (ignored by
# recovery so a mid-copy crash never archives a partial file), promotes the
# complete copy to .pending.<utc-ts>.<suffix>, truncates the live log in place,
# compresses via `gzip -c` (never unlinking the staging copy until .1.gz is
# installed), then shifts existing .gz generations and installs .1.gz. If
# compression fails (e.g. full disk), the .pending.* copy is preserved and
# automatically archived oldest-first by mtime on the next run once space
# returns. Any lines emitted in the brief copy-to-truncate window are lost,
# which is an acceptable tradeoff against restarting live OTP supervision trees.
#
# Userspace by design — no root, no /etc/newsyslog.d. Driven daily by
# scripts/ops/com.unitares.beam-logrotate.plist.template or invoked by hand:
#
#   scripts/ops/rotate-beam-logs.sh            # rotate logs > MAX_BYTES
#   scripts/ops/rotate-beam-logs.sh --force    # rotate existing logs regardless of size
#   scripts/ops/rotate-beam-logs.sh --dry-run  # report actions without modifying files
set -euo pipefail

LOG_DIR="${LOG_DIR:-$HOME/Library/Logs}"
# Bytes. Logs strictly larger than MAX_BYTES are rotated; <= MAX_BYTES are kept.
# Default 32 MiB (33554432 bytes).
MAX_BYTES="${MAX_BYTES:-33554432}"
# Number of compressed .gz generations to retain per log file.
KEEP="${KEEP:-5}"

case "$MAX_BYTES" in
  ''|*[!0-9]*) echo "invalid MAX_BYTES: $MAX_BYTES (expected non-negative integer)" >&2; exit 2 ;;
esac
case "$KEEP" in
  ''|*[!0-9]*) echo "invalid KEEP: $KEEP (expected non-negative integer)" >&2; exit 2 ;;
esac

LOG_NAMES=(
  "unitares-sentinel-beam.log"
  "unitares-lease-plane.log"
  "unitares-wave3a-handlers.log"
  "unitares-dialectic-live.log"
  "unitares-agent-orchestrator.log"
  "unitares-portal.log"
)

force=0
dry_run=0
for arg in "$@"; do
  case "$arg" in
    --force) force=1 ;;
    --dry-run) dry_run=1 ;;
    *) echo "unknown option: $arg" >&2; exit 2 ;;
  esac
done

size_of() {
  # BSD stat (macOS) with GNU stat fallback (Linux CI).
  stat -f%z "$1" 2>/dev/null || stat -c%s "$1"
}

mtime_of() {
  # BSD stat (macOS) with GNU stat fallback (Linux CI).
  stat -f%m "$1" 2>/dev/null || stat -c%Y "$1"
}

LOCK_DIR=""
release_lock() {
  if [ -n "$LOCK_DIR" ]; then
    rm -rf "$LOCK_DIR"
  fi
}

acquire_lock() {
  local target="$LOG_DIR/.rotate-beam-logs.lock"
  if mkdir "$target" 2>/dev/null; then
    LOCK_DIR="$target"
    printf '%s\n' "$$" > "$LOCK_DIR/pid"
    trap release_lock EXIT
    return 0
  fi

  # Reclaim only if the recorded holder PID is demonstrably dead.
  local holder_pid=""
  [ -f "$target/pid" ] && holder_pid="$(cat "$target/pid" 2>/dev/null || true)"
  case "$holder_pid" in
    ''|*[!0-9]*)
      echo "another rotate-beam-logs.sh holds $target; skipping" >&2
      return 1
      ;;
  esac

  if kill -0 "$holder_pid" 2>/dev/null; then
    echo "another rotate-beam-logs.sh (pid $holder_pid) is already running; skipping" >&2
    return 1
  fi

  rm -rf "$target"
  if mkdir "$target" 2>/dev/null; then
    LOCK_DIR="$target"
    printf '%s\n' "$$" > "$LOCK_DIR/pid"
    trap release_lock EXIT
    return 0
  fi

  echo "another rotate-beam-logs.sh acquired $target concurrently; skipping" >&2
  return 1
}

archive_staging() {
  local log="$1" staging="$2" label="$3"

  if [ "$KEEP" -eq 0 ]; then
    rm -f "$staging"
    echo "${label} $log -> truncated (KEEP=0)"
    return 0
  fi

  # Compress with `gzip -c` into a sibling .gz so $staging is never unlinked
  # by gzip itself, even if gzip exits non-zero on a warning. Remove $staging
  # only after .1.gz is installed.
  local gz_tmp="${staging}.gz"
  if ! gzip -c "$staging" > "$gz_tmp"; then
    rm -f "$gz_tmp"
    echo "ERROR: gzip failed for $staging; preserved uncompressed copy and kept existing generations" >&2
    return 1
  fi

  # Age existing generations oldest-first so .1.gz is free.
  local i
  for (( i = KEEP - 1; i >= 1; i-- )); do
    [ -f "$log.$i.gz" ] && mv -f "$log.$i.gz" "$log.$((i + 1)).gz"
  done
  rm -f "$log.$((KEEP + 1)).gz"

  if mv -f "$gz_tmp" "$log.1.gz"; then
    rm -f "$staging"
    echo "${label} $log -> $log.1.gz"
  else
    rm -f "$gz_tmp"
    echo "ERROR: failed to install $gz_tmp -> $log.1.gz; preserved uncompressed copy $staging" >&2
    return 1
  fi
}

cleanup_orphaned_copies() {
  local log="$1"
  [ "$dry_run" -eq 1 ] && return 0

  local prev_nullglob=0
  shopt -q nullglob && prev_nullglob=1
  shopt -s nullglob
  local copies=("${log}".copying.*)
  [ "$prev_nullglob" -eq 0 ] && shopt -u nullglob

  if [ "${#copies[@]}" -eq 0 ]; then
    return 0
  fi

  local f
  for f in "${copies[@]}"; do
    [ -f "$f" ] && [ ! -L "$f" ] && rm -f "$f"
  done
}

recover_pending() {
  local log="$1"
  local rc=0
  local prev_nullglob=0
  shopt -q nullglob && prev_nullglob=1
  shopt -s nullglob
  local pending=("${log}".pending.*)
  [ "$prev_nullglob" -eq 0 ] && shopt -u nullglob

  if [ "${#pending[@]}" -eq 0 ]; then
    return 0
  fi

  # Recover oldest-first by mtime (tie-breaking on filename, which includes the
  # UTC timestamp) so newer snapshots always end up in lower .N.gz slots and
  # KEEP prunes the oldest generations, never newer ones.
  local ordered=""
  local f
  for f in "${pending[@]}"; do
    case "$f" in
      *.gz) continue ;;
    esac
    [ -f "$f" ] && [ ! -L "$f" ] || continue
    ordered="${ordered}$(mtime_of "$f")	${f}
"
  done

  [ -z "$ordered" ] && return 0

  local staging
  while IFS= read -r staging; do
    [ -n "$staging" ] || continue
    if [ "$dry_run" -eq 1 ]; then
      echo "would recover $staging -> $log.1.gz"
      continue
    fi
    local st_size
    st_size="$(size_of "$staging")"
    archive_staging "$log" "$staging" "recovered (${st_size} bytes)" || rc=1
  done < <(printf '%s' "$ordered" | sort -t$'\t' -k1,1n -k2,2 | cut -f2-)

  return "$rc"
}

rotate() {
  local log="$1" size="$2"

  if [ "$dry_run" -eq 1 ]; then
    echo "would rotate $log (${size} bytes)"
    return 0
  fi

  # Copy into a .copying.* temp file first (ignored by recover_pending) so a
  # process killed mid-copy never leaves a partial file that looks complete.
  local tmp
  if ! tmp="$(mktemp "${log}.copying.XXXXXX")"; then
    return 1
  fi

  if ! cp "$log" "$tmp"; then
    rm -f "$tmp"
    return 1
  fi

  # Promote the completed copy to .pending.<utc-ts>.<suffix> BEFORE truncating
  # the live log: if killed after truncation, the complete copy is guaranteed
  # recoverable; if truncation itself fails, remove $pending and leave $log alone.
  local suffix="${tmp##*.}"
  local pending="${log}.pending.$(date -u +%Y%m%dT%H%M%SZ).${suffix}"
  if ! mv -f "$tmp" "$pending"; then
    rm -f "$tmp"
    return 1
  fi

  # Truncate IN PLACE. Never rm/mv "$log": a new inode orphans launchd's fd.
  if ! : > "$log"; then
    rm -f "$pending"
    return 1
  fi

  archive_staging "$log" "$pending" "rotated (${size} bytes)"
}

if [ ! -d "$LOG_DIR" ]; then
  echo "skip $LOG_DIR (missing directory)"
  exit 0
fi

if [ "$dry_run" -eq 0 ]; then
  if ! acquire_lock; then
    exit 0
  fi
fi

status=0
for name in "${LOG_NAMES[@]}"; do
  log="$LOG_DIR/$name"
  cleanup_orphaned_copies "$log"
  recover_pending "$log" || status=1

  if [ -L "$log" ] || [ ! -f "$log" ]; then
    echo "skip $log (missing or symlink)"
    continue
  fi

  size="$(size_of "$log")"

  if [ "$force" -eq 1 ] || [ "$size" -gt "$MAX_BYTES" ]; then
    rotate "$log" "$size" || status=1
  else
    echo "keep $log (${size} bytes, <= ${MAX_BYTES})"
  fi
done

exit "$status"
