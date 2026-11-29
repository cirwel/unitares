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
# LOG_DIR (with a serialized reclaim gate for stale locks). Each rotation copies
# into a .copying.* temp file (ignored by recovery so a mid-copy crash never
# archives a partial file), promotes the complete copy to
# .truncating.<utc-ts>.<suffix>, truncates the live log in place, promotes the
# copy to .pending.<utc-ts>.<suffix>, compresses via `gzip -c` into
# .pending.<utc-ts>.<suffix>.gz.tmp, promotes that archive to
# .pending.<utc-ts>.<suffix>.gz and removes the uncompressed copy before
# shifting generations (resumably from the lowest free slot) and atomically
# renaming .pending.<utc-ts>.<suffix>.gz into .1.gz in a single mv. On recovery,
# any leftover .truncating.* file is compared against the live log's leading
# bytes: if the live log was not yet truncated, the duplicate .truncating.* file
# is discarded; if truncation already happened, it is promoted to .pending.* and
# archived. Because the uncompressed copy is removed before shifting and the
# final install is a single atomic rename, a crash or failure at any step
# neither loses data nor causes recovery to double-shift or duplicate an
# installed snapshot. If compression, shifting, or install fails, the preserved
# .pending.* or .pending.*.gz snapshot is automatically recovered oldest-first
# by mtime on the next run; any recovery failure stops further rotation of that
# log on that run to preserve chronological slot order. Any lines emitted in the
# brief copy-to-truncate window are lost, which is an acceptable tradeoff against
# restarting live OTP supervision trees.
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
# Age threshold (seconds) after which a lock is treated as stale even if its
# PID was reused by an unrelated process (default 1 hour).
LOCK_STALE_SECONDS="${LOCK_STALE_SECONDS:-3600}"

case "$MAX_BYTES" in
  ''|*[!0-9]*) echo "invalid MAX_BYTES: $MAX_BYTES (expected non-negative integer)" >&2; exit 2 ;;
esac
case "$KEEP" in
  ''|*[!0-9]*) echo "invalid KEEP: $KEEP (expected non-negative integer)" >&2; exit 2 ;;
esac
case "$LOCK_STALE_SECONDS" in
  ''|*[!0-9]*) echo "invalid LOCK_STALE_SECONDS: $LOCK_STALE_SECONDS (expected integer >= 60)" >&2; exit 2 ;;
esac
MAX_BYTES=$((10#$MAX_BYTES))
KEEP=$((10#$KEEP))
LOCK_STALE_SECONDS=$((10#$LOCK_STALE_SECONDS))
if [ "$LOCK_STALE_SECONDS" -lt 60 ]; then
  echo "invalid LOCK_STALE_SECONDS: $LOCK_STALE_SECONDS (expected integer >= 60)" >&2
  exit 2
fi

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
RECLAIM_DIR=""
release_lock() {
  if [ -n "$RECLAIM_DIR" ]; then
    rm -rf "$RECLAIM_DIR"
  fi
  if [ -n "$LOCK_DIR" ]; then
    # Only remove the lock directory if our own PID still owns it.
    if [ -f "$LOCK_DIR/pid" ] && [ "$(cat "$LOCK_DIR/pid" 2>/dev/null || true)" = "$$" ]; then
      rm -rf "$LOCK_DIR"
    fi
  fi
}

lock_age_seconds() {
  local now mtime
  now="$(date +%s)"
  mtime="$(mtime_of "$1" 2>/dev/null || echo "$now")"
  echo $(( now - mtime ))
}

lock_is_stale() {
  local target="$1"
  local age holder_pid=""
  age="$(lock_age_seconds "$target")"
  if [ -f "$target/pid" ]; then
    holder_pid="$(cat "$target/pid" 2>/dev/null || true)"
  fi
  case "$holder_pid" in
    ''|*[!0-9]*)
      # Missing/unparseable pid: stale once >= 60s old (avoids racing a brand-new holder).
      [ "$age" -ge 60 ]
      return $?
      ;;
  esac
  if ! kill -0 "$holder_pid" 2>/dev/null; then
    return 0
  fi
  if [ "$age" -lt "$LOCK_STALE_SECONDS" ]; then
    return 1
  fi
  # Past LOCK_STALE_SECONDS with a live PID: only treat as stale when the PID
  # was reused by an unrelated process, never while rotate-beam-logs.sh itself
  # is still running (e.g. after machine sleep or slow I/O).
  local cmd=""
  if cmd="$(ps -ww -p "$holder_pid" -o args= 2>/dev/null)"; then
    case "$cmd" in
      *rotate-beam-logs*) return 1 ;;
      '') ! kill -0 "$holder_pid" 2>/dev/null; return $? ;;
      *) return 0 ;;
    esac
  fi
  ! kill -0 "$holder_pid" 2>/dev/null
}

# Return codes:
#   0 = lock acquired
#   1 = active holder already running (caller exits 0)
#   2 = error acquiring/verifying lock (caller exits 1)
acquire_lock() {
  local target="$LOG_DIR/.rotate-beam-logs.lock"
  if mkdir "$target" 2>/dev/null; then
    LOCK_DIR="$target"
    trap release_lock EXIT
    if ! printf '%s\n' "$$" > "$LOCK_DIR/pid"; then
      rm -rf "$LOCK_DIR"
      LOCK_DIR=""
      echo "ERROR: failed to write pid into $target" >&2
      return 2
    fi
    return 0
  fi

  if [ ! -d "$target" ]; then
    echo "ERROR: cannot create lock directory $target (check permissions or disk space)" >&2
    return 2
  fi

  if ! lock_is_stale "$target"; then
    local holder_pid=""
    if [ -f "$target/pid" ]; then
      holder_pid="$(cat "$target/pid" 2>/dev/null || true)"
    fi
    case "$holder_pid" in
      ''|*[!0-9]*)
        echo "ERROR: lock $target has no readable pid yet; cannot verify active holder" >&2
        return 2
        ;;
    esac
    if kill -0 "$holder_pid" 2>/dev/null; then
      echo "another rotate-beam-logs.sh (pid $holder_pid) is already running; skipping" >&2
      return 1
    fi
    echo "ERROR: lock $target state changed unexpectedly" >&2
    return 2
  fi

  # Serialize stale-lock reclamation so two concurrent runs cannot delete each
  # other's newly created lock directory.
  local reclaim="${target}.reclaim"
  if ! mkdir "$reclaim" 2>/dev/null; then
    if [ ! -d "$reclaim" ]; then
      echo "ERROR: cannot create reclaim lock $reclaim" >&2
      return 2
    fi
    if [ "$(lock_age_seconds "$reclaim")" -ge 60 ]; then
      echo "ERROR: stale reclaim lock $reclaim exists; manual check required" >&2
      return 2
    fi
    echo "another rotate-beam-logs.sh is reclaiming $target; skipping" >&2
    return 1
  fi
  RECLAIM_DIR="$reclaim"
  trap release_lock EXIT

  # Re-check staleness inside the reclaim lock before removing $target.
  if [ -d "$target" ] && ! lock_is_stale "$target"; then
    rm -rf "$RECLAIM_DIR"
    RECLAIM_DIR=""
    echo "another rotate-beam-logs.sh took $target; skipping" >&2
    return 1
  fi

  rm -rf "$target"
  if mkdir "$target" 2>/dev/null; then
    LOCK_DIR="$target"
    if ! printf '%s\n' "$$" > "$LOCK_DIR/pid"; then
      rm -rf "$LOCK_DIR"
      LOCK_DIR=""
      echo "ERROR: failed to write pid into $target" >&2
      return 2
    fi
    rm -rf "$RECLAIM_DIR"
    RECLAIM_DIR=""
    return 0
  fi

  echo "ERROR: failed to recreate lock directory $target after stale reclaim" >&2
  return 2
}

prune_excess_generations() {
  local log="$1"
  local prev_nullglob=0
  shopt -q nullglob && prev_nullglob=1
  shopt -s nullglob
  local archives=("${log}".*.gz)
  [ "$prev_nullglob" -eq 0 ] && shopt -u nullglob

  if [ "${#archives[@]}" -eq 0 ]; then
    return 0
  fi

  local f tail gen prune_status=0
  for f in "${archives[@]}"; do
    # Only match strict canonical numbered generations: <log>.<1..N>.gz
    tail="${f#"${log}."}"
    gen="${tail%.gz}"
    case "$gen" in
      ''|0*|*[!0-9]*) continue ;;
    esac
    if [ "${#gen}" -gt 18 ] || (( gen > KEEP )); then
      if [ -f "$f" ] || [ -L "$f" ]; then
        if ! rm -f "$f"; then
          echo "ERROR: failed to prune excess generation $f" >&2
          prune_status=1
        fi
      fi
    fi
  done
  return "$prune_status"
}

archive_staging() {
  local log="$1" staging="$2" label="$3"

  if [ "$KEEP" -eq 0 ]; then
    if ! rm -f "$staging" "${staging}.gz"; then
      echo "ERROR: failed to remove staging snapshot $staging" >&2
      return 1
    fi
    if ! prune_excess_generations "$log"; then
      return 1
    fi
    echo "${label} $log -> truncated (KEEP=0)"
    return 0
  fi

  # Produce a single finalized compressed snapshot (.pending.<ts>.<suffix>.gz)
  # and remove the uncompressed copy BEFORE shifting or installing .1.gz. That
  # way the final `mv -f "$gz_ready" "$log.1.gz"` atomically installs .1.gz and
  # consumes the pending snapshot in one rename, eliminating any window where
  # .1.gz is installed while a pending duplicate still remains on disk.
  local gz_ready=""
  case "$staging" in
    *.gz)
      gz_ready="$staging"
      ;;
    *)
      gz_ready="${staging}.gz"
      if [ -f "$gz_ready" ] && [ ! -L "$gz_ready" ]; then
        # Recovering a crash between finalizing $gz_ready and removing $staging.
        touch -r "$staging" "$gz_ready" 2>/dev/null || true
      else
        local gz_tmp="${gz_ready}.tmp"
        if ! gzip -c "$staging" > "$gz_tmp"; then
          rm -f "$gz_tmp"
          echo "ERROR: gzip failed for $staging; preserved uncompressed copy and kept existing generations" >&2
          return 1
        fi
        touch -r "$staging" "$gz_tmp" 2>/dev/null || true
        if ! mv -f "$gz_tmp" "$gz_ready"; then
          rm -f "$gz_tmp"
          echo "ERROR: failed to finalize $gz_ready; preserved uncompressed copy $staging" >&2
          return 1
        fi
      fi
      if ! rm -f "$staging"; then
        echo "ERROR: failed to remove uncompressed staging copy $staging after finalizing $gz_ready" >&2
        return 1
      fi
      ;;
  esac

  # Verify no active archive slot is a directory before shifting any files.
  local i dst
  for (( i = 1; i <= KEEP; i++ )); do
    if [ -d "$log.$i.gz" ]; then
      echo "ERROR: archive slot $log.$i.gz is a directory; preserved archive $gz_ready" >&2
      return 1
    fi
  done

  # Find the lowest free slot in 1..KEEP so shifting is idempotent and
  # resumable across crashes or failed installs:
  # - If .1.gz is already free (retry after a failed install or crash), zero
  #   shifts run and .2.gz..KEEP.gz are not re-shifted or lost.
  # - If a mid-shift failure left a gap at slot k <= KEEP, only slots (k-1)..1
  #   shift into k..2, leaving slots (k+1)..KEEP untouched.
  # - If all slots 1..KEEP are occupied, slots (KEEP-1)..1 shift into KEEP..2.
  local top=$((KEEP - 1))
  for (( i = 1; i <= KEEP; i++ )); do
    if [ ! -e "$log.$i.gz" ]; then
      top=$((i - 1))
      break
    fi
  done

  # Age existing generations oldest-first so .1.gz is free. Abort before
  # overwriting .1.gz if any shift fails so retained logs are never destroyed.
  for (( i = top; i >= 1; i-- )); do
    dst="$log.$((i + 1)).gz"
    if ! mv -f "$log.$i.gz" "$dst"; then
      echo "ERROR: failed to shift $log.$i.gz -> $dst; preserved archive $gz_ready" >&2
      return 1
    fi
  done

  if ! mv -f "$gz_ready" "$log.1.gz"; then
    echo "ERROR: failed to install $gz_ready -> $log.1.gz; preserved archive $gz_ready" >&2
    return 1
  fi
  if ! prune_excess_generations "$log"; then
    return 1
  fi
  echo "${label} $log -> $log.1.gz"
}

cleanup_orphaned_copies() {
  local log="$1"
  [ "$dry_run" -eq 1 ] && return 0

  local prev_nullglob=0
  shopt -q nullglob && prev_nullglob=1
  shopt -s nullglob
  local copies=("${log}".copying.* "${log}".pending.*.gz.tmp)
  [ "$prev_nullglob" -eq 0 ] && shopt -u nullglob

  if [ "${#copies[@]}" -eq 0 ]; then
    return 0
  fi

  local f
  for f in "${copies[@]}"; do
    if [ -f "$f" ] && [ ! -L "$f" ]; then
      rm -f "$f"
    fi
  done
  return 0
}

reconcile_truncating() {
  local log="$1"
  local prev_nullglob=0
  shopt -q nullglob && prev_nullglob=1
  shopt -s nullglob
  local truncs=("${log}".truncating.*)
  [ "$prev_nullglob" -eq 0 ] && shopt -u nullglob

  if [ "${#truncs[@]}" -eq 0 ]; then
    return 0
  fi

  local f t_size l_size rest pending
  for f in "${truncs[@]}"; do
    [ -f "$f" ] && [ ! -L "$f" ] || continue
    t_size="$(size_of "$f")"
    if [ "$t_size" -eq 0 ]; then
      if [ "$dry_run" -eq 1 ]; then
        echo "would discard empty pre-truncate copy $f"
      elif ! rm -f "$f"; then
        echo "ERROR: failed to remove empty pre-truncate copy $f" >&2
        return 1
      fi
      continue
    fi

    # If the live log still begins with the exact bytes of $f, the process
    # died before `: > "$log"` ran: discard $f so the live log is rotated once
    # rather than archived twice (which would displace an older generation).
    if [ -f "$log" ] && [ ! -L "$log" ]; then
      l_size="$(size_of "$log")"
      if [ "$l_size" -ge "$t_size" ] && head -c "$t_size" "$log" | cmp -s "$f" -; then
        if [ "$dry_run" -eq 1 ]; then
          echo "would discard pre-truncate copy $f (still present in $log)"
        elif ! rm -f "$f"; then
          echo "ERROR: failed to remove pre-truncate copy $f" >&2
          return 1
        fi
        continue
      fi
    fi

    # Truncation already happened (or the live log was replaced/removed):
    # promote $f to .pending.* so recover_pending archives it in order.
    rest="${f#"${log}.truncating."}"
    pending="${log}.pending.${rest}"
    if [ "$dry_run" -eq 1 ]; then
      echo "would promote post-truncate copy $f -> $pending"
      continue
    fi
    if ! mv -f "$f" "$pending"; then
      echo "ERROR: failed to promote $f -> $pending" >&2
      return 1
    fi
  done
  return 0
}

recover_pending() {
  local log="$1"
  local prev_nullglob=0
  shopt -q nullglob && prev_nullglob=1
  shopt -s nullglob
  local pending=("${log}".pending.*)
  [ "$prev_nullglob" -eq 0 ] && shopt -u nullglob

  if [ "${#pending[@]}" -eq 0 ]; then
    return 0
  fi

  # Recover oldest-first by mtime (tie-breaking on filename, which includes the
  # UTC timestamp) so newer snapshots always land in lower .N.gz slots and KEEP
  # prunes the oldest generations, never newer ones. Stop at the first failure
  # so a newer snapshot is never archived ahead of a failed older one.
  local ordered=""
  local f
  for f in "${pending[@]}"; do
    case "$f" in
      *.gz.tmp) continue ;;
      *.gz)
        # If the uncompressed counterpart still exists (crash between finalizing
        # .gz and removing the uncompressed file), process only the uncompressed
        # entry so the snapshot is installed once in its original mtime order.
        if [ -f "${f%.gz}" ] && [ ! -L "${f%.gz}" ]; then
          continue
        fi
        ;;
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
    if ! archive_staging "$log" "$staging" "recovered (${st_size} bytes)"; then
      return 1
    fi
  done < <(printf '%s' "$ordered" | sort -t$'\t' -k1,1n -k2,2 | cut -f2-)

  return 0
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

  # Promote the completed copy to .truncating.<utc-ts>.<suffix> BEFORE
  # truncating the live log, then to .pending.<utc-ts>.<suffix> immediately
  # after truncation completes. On crash, reconcile_truncating checks whether
  # $log still starts with the exact bytes of $truncating: if un-truncated, it
  # discards the duplicate; if truncated, it promotes $truncating to $pending.
  local suffix="${tmp##*.}"
  local stamp
  stamp="$(date -u +%Y%m%dT%H%M%SZ).${suffix}"
  local truncating="${log}.truncating.${stamp}"
  local pending="${log}.pending.${stamp}"
  if ! mv -f "$tmp" "$truncating"; then
    rm -f "$tmp"
    return 1
  fi

  # Truncate IN PLACE. Never rm/mv "$log": a new inode orphans launchd's fd.
  if ! : > "$log"; then
    rm -f "$truncating"
    return 1
  fi

  if ! mv -f "$truncating" "$pending"; then
    echo "ERROR: failed to promote $truncating -> $pending after truncating $log" >&2
    return 1
  fi

  archive_staging "$log" "$pending" "rotated (${size} bytes)"
}

if [ ! -d "$LOG_DIR" ]; then
  echo "skip $LOG_DIR (missing directory)"
  exit 0
fi

if [ "$dry_run" -eq 0 ]; then
  lock_rc=0
  acquire_lock || lock_rc=$?
  if [ "$lock_rc" -eq 1 ]; then
    exit 0
  elif [ "$lock_rc" -ne 0 ]; then
    exit 1
  fi
fi

status=0
for name in "${LOG_NAMES[@]}"; do
  log="$LOG_DIR/$name"
  cleanup_orphaned_copies "$log"
  if ! reconcile_truncating "$log"; then
    status=1
    continue
  fi
  if ! recover_pending "$log"; then
    status=1
    continue
  fi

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
