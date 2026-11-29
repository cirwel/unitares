#!/usr/bin/env bash
# Rotate UNITARES BEAM launchd service logs by COPY-THEN-TRUNCATE.
#
# macOS newsyslog renames the log file and has no copytruncate option. launchd
# opens StandardOutPath/StandardErrorPath once and hands the fd to the child
# BEAM process, so a rename-based rotation leaves the running VM writing to an
# unlinked/renamed inode while the newly created log stays empty until restart.
#
# Truncating in place preserves the inode so launchd's held fd stays valid and
# writes continue into the same path. Copy to a unique staging file first,
# truncate in place, compress via `gzip -c` (never unlinking the staging copy
# until the archive is installed as .1.gz), then shift existing .gz generations
# and install .1.gz. If compression fails (e.g. full disk), the staging file is
# preserved untouched and automatically archived on the next run once space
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

recover_pending() {
  local log="$1"
  local rc=0
  local prev_nullglob=0
  shopt -q nullglob && prev_nullglob=1
  shopt -s nullglob
  local pending=("${log}".rotating.*)
  [ "$prev_nullglob" -eq 0 ] && shopt -u nullglob

  if [ "${#pending[@]}" -eq 0 ]; then
    return 0
  fi

  local staging
  for staging in "${pending[@]}"; do
    case "$staging" in
      *.gz) continue ;;
    esac
    [ -f "$staging" ] && [ ! -L "$staging" ] || continue
    if [ "$dry_run" -eq 1 ]; then
      echo "would recover $staging -> $log.1.gz"
      continue
    fi
    local st_size
    st_size="$(size_of "$staging")"
    archive_staging "$log" "$staging" "recovered (${st_size} bytes)" || rc=1
  done

  return "$rc"
}

rotate() {
  local log="$1" size="$2"

  if [ "$dry_run" -eq 1 ]; then
    echo "would rotate $log (${size} bytes)"
    return 0
  fi

  # Unique filename per attempt so a later run (even with a reused PID) never
  # overwrites a staging copy preserved from an earlier failed compression.
  local tmp
  if ! tmp="$(mktemp "${log}.rotating.XXXXXX")"; then
    return 1
  fi

  if ! cp "$log" "$tmp"; then
    rm -f "$tmp"
    return 1
  fi

  # Truncate IN PLACE. Never rm/mv "$log": a new inode orphans launchd's fd.
  if ! : > "$log"; then
    rm -f "$tmp"
    return 1
  fi

  archive_staging "$log" "$tmp" "rotated (${size} bytes)"
}

status=0
for name in "${LOG_NAMES[@]}"; do
  log="$LOG_DIR/$name"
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
