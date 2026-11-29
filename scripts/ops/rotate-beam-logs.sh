#!/usr/bin/env bash
# Rotate UNITARES BEAM launchd service logs by COPY-THEN-TRUNCATE.
#
# macOS newsyslog renames the log file and has no copytruncate option. launchd
# opens StandardOutPath/StandardErrorPath once and hands the fd to the child
# BEAM process, so a rename-based rotation leaves the running VM writing to an
# unlinked/renamed inode while the newly created log stays empty until restart.
#
# Truncating in place preserves the inode so launchd's held fd stays valid and
# writes continue into the same path. Copy to a staging file first, truncate in
# place, compress the copy, then shift existing .gz generations and install
# .1.gz (preserving the staging copy and old generations if compression fails).
# Any lines emitted in the brief copy-to-truncate window are lost, which is an
# acceptable tradeoff against restarting live OTP supervision trees.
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

rotate() {
  local log="$1" size="$2"

  if [ "$dry_run" -eq 1 ]; then
    echo "would rotate $log (${size} bytes)"
    return 0
  fi

  local tmp="${log}.rotating.$$"
  if ! cp -p "$log" "$tmp"; then
    rm -f "$tmp"
    return 1
  fi

  # Truncate IN PLACE. Never rm/mv "$log": a new inode orphans launchd's fd.
  if ! : > "$log"; then
    rm -f "$tmp"
    return 1
  fi

  if [ "$KEEP" -eq 0 ]; then
    rm -f "$tmp"
    echo "rotated $log (${size} bytes) -> truncated (KEEP=0)"
    return 0
  fi

  # Compress BEFORE shifting existing generations. If gzip fails (e.g. disk
  # full), keep the uncompressed staging copy intact and leave existing .gz
  # generations untouched rather than destroying the only copy of the log.
  if ! gzip -f "$tmp"; then
    rm -f "${tmp}.gz"
    echo "ERROR: gzip failed for $tmp; preserved uncompressed copy and kept existing generations" >&2
    return 1
  fi

  # Age existing generations oldest-first so .1.gz is free.
  local i
  for (( i = KEEP - 1; i >= 1; i-- )); do
    [ -f "$log.$i.gz" ] && mv -f "$log.$i.gz" "$log.$((i + 1)).gz"
  done
  rm -f "$log.$((KEEP + 1)).gz"

  if mv -f "${tmp}.gz" "$log.1.gz"; then
    echo "rotated $log (${size} bytes) -> $log.1.gz"
  else
    echo "ERROR: failed to install ${tmp}.gz -> $log.1.gz; archive left at ${tmp}.gz" >&2
    return 1
  fi
}

status=0
for name in "${LOG_NAMES[@]}"; do
  log="$LOG_DIR/$name"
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
