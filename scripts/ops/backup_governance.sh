#!/usr/bin/env bash
# backup_governance.sh — Daily PostgreSQL backup for UNITARES governance DB
# Scheduled via ~/Library/LaunchAgents/com.unitares.governance-backup.plist
#
# Dumps the governance database from native Homebrew PostgreSQL@17,
# compresses with gzip into a dot-prefixed mode-0600 staging file, verifies
# integrity + completion marker before atomic rename, and retains the last N
# backup files (by mtime).

set -euo pipefail
umask 077

PG_BIN="${PG_BIN:-/opt/homebrew/opt/postgresql@17/bin}"
BREW_BIN="${BREW_BIN:-/opt/homebrew/bin/brew}"

BACKUP_DIR="${BACKUP_DIR:-$HOME/backups/governance}"
DATABASE="${DATABASE:-governance}"
PG_USER="${PG_USER:-postgres}"
PG_HOST="${PG_HOST:-localhost}"
PG_PORT="${PG_PORT:-5432}"
# Keep the last N backup files (by mtime; must be a positive integer).
KEEP_DAYS="${KEEP_DAYS:-14}"
LOG="${LOG:-$BACKUP_DIR/backup.log}"
LAUNCHD_LOG="$BACKUP_DIR/backup-launchd.log"

# Wait for Postgres (handles slow restarts).
PG_READY_ATTEMPTS="${PG_READY_ATTEMPTS:-30}"
PG_READY_SLEEP_SEC="${PG_READY_SLEEP_SEC:-2}"

# pg_dump transient failure retries.
DUMP_RETRIES="${DUMP_RETRIES:-3}"
DUMP_RETRY_SLEEP_SEC="${DUMP_RETRY_SLEEP_SEC:-5}"

STATUS_JSON="$BACKUP_DIR/last_backup_status.json"
LAST_SUCCESS_FILE="$BACKUP_DIR/last_backup_success.txt"

mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"

TIMESTAMP=$(date -u +%Y%m%d_%H%M%S)
BACKUP_FILE="$BACKUP_DIR/governance_${TIMESTAMP}.sql.gz"
# Dot-prefixed staging path in the destination directory so governance_*.sql.gz
# and governance_* globs never select an in-flight dump and mv stays atomic.
STAGE_FILE="$BACKUP_DIR/.governance_${TIMESTAMP}.sql.gz.tmp.$$"

cleanup() {
    rm -f "$STAGE_FILE" \
          "${STATUS_JSON}.tmp.$$" \
          "${LAST_SUCCESS_FILE}.tmp.$$" \
          "${LOG}.tmp.$$" 2>/dev/null || true
}
trap cleanup EXIT

log() {
    # Best-effort under ENOSPC so a full disk never aborts before alert_failure.
    {
        echo "[$(date '+%Y-%m-%d %H:%M:%S')] $1" >> "$LOG"
        chmod 600 "$LOG"
    } 2>/dev/null || true
}

json_escape() {
    local s="$1"
    s="${s//\\/\\\\}"
    s="${s//\"/\\\"}"
    s="${s//$'\n'/\\n}"
    s="${s//$'\r'/\\r}"
    s="${s//$'\t'/\\t}"
    printf '%s' "$s"
}

write_status_error() {
    local detail="${1:-}"
    local tmp="${STATUS_JSON}.tmp.$$"
    local ts
    ts=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    {
        printf '{"status": "error", "timestamp": "%s", "detail": "%s"}\n' \
            "$(json_escape "$ts")" "$(json_escape "$detail")" >"$tmp" \
            && chmod 600 "$tmp" \
            && mv "$tmp" "$STATUS_JSON"
    } 2>/dev/null || true
}

write_status_ok() {
    local backup_path="$1"
    local tmp="${STATUS_JSON}.tmp.$$"
    local ts
    ts=$(date -u +%Y-%m-%dT%H:%M:%SZ)
    printf '{"status": "ok", "timestamp": "%s", "file": "%s"}\n' \
        "$(json_escape "$ts")" "$(json_escape "$backup_path")" >"$tmp"
    chmod 600 "$tmp"
    mv "$tmp" "$STATUS_JSON"
}

write_last_success() {
    local ts="$1"
    local tmp="${LAST_SUCCESS_FILE}.tmp.$$"
    printf '%s\n' "$ts" >"$tmp"
    chmod 600 "$tmp"
    mv "$tmp" "$LAST_SUCCESS_FILE"
}

alert_failure() {
    local msg="$1"
    if [ "${UNITARES_BACKUP_NO_ALERT:-0}" = "1" ]; then
        return 0
    fi
    if [ "$(uname -s)" = "Darwin" ]; then
        osascript -e "display notification \"${msg//\"/\\\"}\" with title \"Governance backup failed\"" 2>/dev/null || true
    fi
}

remediate_existing_modes_and_stale_stages() {
    # Tighten any pre-existing 0644 dumps/logs and reclaim >24h (-mmin +1440)
    # orphaned staging files before dumping so a prior SIGKILL does not wedge disk.
    local f
    for f in "$BACKUP_DIR"/governance_*.sql.gz "$LAUNCHD_LOG"; do
        [ -f "$f" ] && chmod 600 "$f" 2>/dev/null || true
    done
    find "$BACKUP_DIR" -maxdepth 1 -name '.governance_*.sql.gz.tmp.*' -mmin +1440 -delete 2>/dev/null || true
}

ensure_postgres_running() {
    if "$PG_BIN/pg_isready" -h "$PG_HOST" -p "$PG_PORT" -q 2>/dev/null; then
        return 0
    fi

    log "WARN: PostgreSQL not reachable; attempting to start via brew services"
    if [ -x "$BREW_BIN" ]; then
        "$BREW_BIN" services start postgresql@17 2>/dev/null || true
    else
        brew services start postgresql@17 2>/dev/null || true
    fi
    sleep 2

    if ! "$PG_BIN/pg_isready" -h "$PG_HOST" -p "$PG_PORT" -q 2>/dev/null; then
        log "ERROR: PostgreSQL not reachable after start attempt"
        write_status_error "PostgreSQL not reachable"
        alert_failure "Governance backup: PostgreSQL not running"
        return 1
    fi

    log "PostgreSQL is running"
    return 0
}

wait_for_postgres() {
    local i=0
    while [ "$i" -lt "$PG_READY_ATTEMPTS" ]; do
        if "$PG_BIN/pg_isready" -h "$PG_HOST" -p "$PG_PORT" -U "$PG_USER" -d "$DATABASE" >/dev/null 2>&1; then
            return 0
        fi
        i=$((i + 1))
        sleep "$PG_READY_SLEEP_SEC"
    done
    log "ERROR: Postgres not ready after ${PG_READY_ATTEMPTS} attempts (${PG_READY_SLEEP_SEC}s)"
    write_status_error "Postgres not ready (pg_isready timeout)"
    alert_failure "Governance backup: database not ready"
    return 1
}

run_pg_dump() {
    rm -f "$STAGE_FILE"
    (set -o pipefail; "$PG_BIN/pg_dump" -h "$PG_HOST" -p "$PG_PORT" -U "$PG_USER" "$DATABASE" | gzip >"$STAGE_FILE")
}

# Verify gzip stream and pg_dump's completion trailer in one pass.
verify_backup_artifact() {
    local target="$1"
    if ! gzip -t "$target" 2>/dev/null; then
        log "ERROR: backup gzip failed integrity test (gzip -t)"
        return 1
    fi
    local tail_out
    tail_out=$(gunzip -c "$target" 2>/dev/null | tail -15 || true)
    if ! printf '%s\n' "$tail_out" | grep -q "PostgreSQL database dump complete"; then
        log "ERROR: backup missing pg_dump completion marker — likely truncated"
        return 1
    fi
    return 0
}

prune_old_backups() {
    local pruned=0
    local old_file=""
    local old_list
    old_list=$(ls -1t "$BACKUP_DIR"/governance_*.sql.gz 2>/dev/null | tail -n +$((KEEP_DAYS + 1)) || true)
    if [ -n "$old_list" ]; then
        while IFS= read -r old_file; do
            [ -n "$old_file" ] || continue
            if rm -f -- "$old_file" 2>/dev/null; then
                pruned=$((pruned + 1))
            fi
        done <<EOF
$old_list
EOF
    fi
    if [ "$pruned" -gt 0 ]; then
        log "Pruned $pruned old backup(s)"
    fi
}

# --- main ---

if ! [[ "$KEEP_DAYS" =~ ^[0-9]{1,9}$ ]] || [ "$((10#$KEEP_DAYS))" -lt 1 ]; then
    log "ERROR: KEEP_DAYS must be a positive integer (got '$KEEP_DAYS')"
    write_status_error "KEEP_DAYS must be a positive integer (got '$KEEP_DAYS')"
    alert_failure "Governance backup: invalid KEEP_DAYS"
    exit 1
fi
KEEP_DAYS=$((10#$KEEP_DAYS))

remediate_existing_modes_and_stale_stages

if ! ensure_postgres_running; then
    exit 1
fi

if ! wait_for_postgres; then
    exit 1
fi

log "Starting backup to $BACKUP_FILE"

PUBLISHED=0
attempt=1
while [ "$attempt" -le "$DUMP_RETRIES" ]; do
    if run_pg_dump && verify_backup_artifact "$STAGE_FILE"; then
        chmod 600 "$STAGE_FILE"
        mv "$STAGE_FILE" "$BACKUP_FILE"
        PUBLISHED=1
        SIZE=$(du -h "$BACKUP_FILE" | cut -f1)
        log "Backup complete + verified: $BACKUP_FILE ($SIZE)"
        ts=$(date -u +%Y-%m-%dT%H:%M:%SZ)
        write_last_success "$ts"
        write_status_ok "$BACKUP_FILE"
        break
    fi
    rm -f "$STAGE_FILE"
    if [ "$attempt" -lt "$DUMP_RETRIES" ]; then
        log "WARN: pg_dump failed (attempt $attempt/$DUMP_RETRIES), retrying in ${DUMP_RETRY_SLEEP_SEC}s"
        sleep "$DUMP_RETRY_SLEEP_SEC"
    fi
    attempt=$((attempt + 1))
done

if [ "$PUBLISHED" != "1" ]; then
    log "ERROR: pg_dump failed after $DUMP_RETRIES attempts"
    write_status_error "pg_dump failed"
    alert_failure "Governance backup: pg_dump failed"
    exit 1
fi

prune_old_backups

# Trim logs (keep last 200 lines) with atomic mode-0600 replacement.
for target_log in "$LOG" "$LAUNCHD_LOG"; do
    if [ -f "$target_log" ] && [ "$(wc -l < "$target_log")" -gt 200 ]; then
        tail -200 "$target_log" >"${target_log}.tmp.$$" \
            && chmod 600 "${target_log}.tmp.$$" \
            && mv "${target_log}.tmp.$$" "$target_log" || true
    fi
done

exit 0
