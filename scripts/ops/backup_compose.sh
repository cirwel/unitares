#!/usr/bin/env bash
# backup_compose.sh — Verified PostgreSQL + Redis + server-data backup for
# Docker Compose deployments (local or cloud VPS).
#
# Stages all artifacts in a per-run directory and publishes mode-0600 files into
# $BACKUP_DIR only after every store and optional encryption step succeeds,
# keeping scripts/ops/check_governance_backup_health.sh accurate even if a
# partial stage fails on the first-ever run:
#   1. PostgreSQL + Apache AGE SQL dump (`governance_<ts>.sql.gz`), verified
#      with `gzip -t` and pg_dump's completion trailer.
#   2. Optional Redis RDB snapshot (`redis_<ts>.rdb`) when the Redis container
#      is running (or opted in via `REDIS_URL`/`REDIS_SENTINEL_HOSTS`/
#      `REDIS_ENABLED=1` or rollback `UNITARES_SESSION_MIRROR_APPLY=0`, in which
#      case a stopped container fails closed): after a fresh `BGSAVE` advances
#      `LASTSAVE` with `rdb_last_bgsave_status:ok`, verified in-container with
#      `redis-check-rdb` (CRC64 + structure) and checked after copy for the
#      `REDISdddd` header and `0xff` EOF marker.
#   3. File-backed governance server data (`governance_data_<ts>.tar.gz`
#      streamed from `/app/data` while skipping `/app/data/hf` model weights in
#      place, without copying weights to host disk) so the auto-generated
#      `continuity_token_secret` travels with the dump.
#   4. Optional recipient-only `age` encryption (`AGE_RECIPIENT` or
#      `AGE_RECIPIENT_FILE`) — keep the private decryption key off the VPS.
#      When an `age` recipient is set, `BACKUP_KEEP_PLAINTEXT` defaults to `0`
#      so new plaintext dumps are removed inside `.stage_<ts>_*` before
#      publishing to `$BACKUP_DIR` (any orphaned `.stage_*` directory from a
#      prior crash is swept on the next lock acquisition; set
#      `PURGE_PRIOR_PLAINTEXT=1` after verifying `age -d` to delete older
#      unencrypted archives from `$BACKUP_DIR`, and `LOCK_MAX_AGE_SEC` bounds
#      unreadable cross-user locks under `hidepid=2`).
#   5. Optional `BACKUP_SYNC_CMD`: receives `BACKUP_DIR`, `BACKUP_STAGE_DIR`,
#      `PG_BACKUP`, `REDIS_BACKUP` (empty when Redis backup was skipped),
#      `REDIS_BACKUP_INCLUDED` (`1` or `0`), `DATA_BACKUP`, and `MANIFEST_FILE`.
#      Prefer copying `$BACKUP_STAGE_DIR`; any hook referencing `$REDIS_BACKUP`
#      directly MUST guard `[ -n "$REDIS_BACKUP" ]` (or check
#      `[ "$REDIS_BACKUP_INCLUDED" = "1" ]`) because Redis is optional.
#
# Note: `.env` itself is NOT copied into these archives; escrow deployment
# credentials separately in a password manager or secret store.

set -euo pipefail
umask 077

DOCKER_BIN="${DOCKER_BIN:-docker}"
PG_CONTAINER="${PG_CONTAINER:-unitares-postgres-age}"
REDIS_CONTAINER="${REDIS_CONTAINER:-unitares-redis}"
GOV_CONTAINER="${GOV_CONTAINER:-unitares-governance-mcp}"

BACKUP_DIR="${BACKUP_DIR:-$HOME/backups/governance}"
DATABASE="${DATABASE:-governance}"
PG_USER="${PG_USER:-postgres}"
KEEP_COUNT="${KEEP_COUNT:-${KEEP_DAYS:-14}}"
LOG="${LOG:-$BACKUP_DIR/backup.log}"

DUMP_RETRIES="${DUMP_RETRIES:-3}"
DUMP_RETRY_SLEEP_SEC="${DUMP_RETRY_SLEEP_SEC:-5}"
REDIS_BGSAVE_TIMEOUT_SEC="${REDIS_BGSAVE_TIMEOUT_SEC:-120}"
LOCK_ORPHAN_SEC="${LOCK_ORPHAN_SEC:-10}"
LOCK_MAX_AGE_SEC="${LOCK_MAX_AGE_SEC:-14400}"

AGE_BIN="${AGE_BIN:-age}"
AGE_RECIPIENT="${AGE_RECIPIENT:-}"
AGE_RECIPIENT_FILE="${AGE_RECIPIENT_FILE:-}"
if [ -n "$AGE_RECIPIENT" ] || [ -n "$AGE_RECIPIENT_FILE" ]; then
    BACKUP_KEEP_PLAINTEXT="${BACKUP_KEEP_PLAINTEXT:-0}"
else
    BACKUP_KEEP_PLAINTEXT="${BACKUP_KEEP_PLAINTEXT:-1}"
fi
PURGE_PRIOR_PLAINTEXT="${PURGE_PRIOR_PLAINTEXT:-0}"
BACKUP_SYNC_CMD="${BACKUP_SYNC_CMD:-}"

STATUS_JSON="$BACKUP_DIR/last_backup_status.json"
LAST_SUCCESS_FILE="$BACKUP_DIR/last_backup_success.txt"
LOCK_DIR="$BACKUP_DIR/.backup.lock"

mkdir -p "$BACKUP_DIR"

TIMESTAMP=$(date -u +%Y%m%d_%H%M%S)
STAGE_DIR=""
LOCK_OWNED=0
LOCK_TOKEN=""
SCRIPT_NAME="$(basename "$0")"
COMPLETED_OK=0
STATUS_WRITTEN=0

log() {
    echo "[$(date -u '+%Y-%m-%d %H:%M:%S')] $1" >> "$LOG"
}

write_status_error() {
    local detail="${1:-}"
    local tmp="${STATUS_JSON}.tmp.$$"
    DETAIL="$detail" TS=$(date -u +%Y-%m-%dT%H:%M:%SZ) python3 -c '
import json, os
print(json.dumps({"status": "error", "timestamp": os.environ["TS"], "detail": os.environ.get("DETAIL", "")}))
' >"$tmp"
    mv "$tmp" "$STATUS_JSON"
    STATUS_WRITTEN=1
}

write_status_ok() {
    local pg_out="$1"
    local redis_out="$2"
    local data_out="$3"
    local manifest_out="$4"
    local tmp="${STATUS_JSON}.tmp.$$"
    PG_OUT="$pg_out" REDIS_OUT="$redis_out" DATA_OUT="$data_out" MANIFEST_OUT="$manifest_out" TS=$(date -u +%Y-%m-%dT%H:%M:%SZ) python3 -c '
import json, os
print(json.dumps({
    "status": "ok",
    "timestamp": os.environ["TS"],
    "file": os.environ["PG_OUT"],
    "redis_file": os.environ["REDIS_OUT"],
    "data_file": os.environ["DATA_OUT"],
    "manifest_file": os.environ["MANIFEST_OUT"],
}))
' >"$tmp"
    mv "$tmp" "$STATUS_JSON"
    STATUS_WRITTEN=1
}

cleanup() {
    local rc=$?
    if [ -n "$STAGE_DIR" ] && [ -d "$STAGE_DIR" ]; then
        rm -rf "$STAGE_DIR"
    fi
    if [ "$LOCK_OWNED" = "1" ]; then
        if [ "$COMPLETED_OK" != "1" ] && [ "$rc" -ne 0 ] && [ "$STATUS_WRITTEN" != "1" ]; then
            log "ERROR: backup aborted unexpectedly (exit $rc)" || true
            write_status_error "backup aborted unexpectedly (exit $rc)" || true
        fi
        if [ -d "$LOCK_DIR" ] && [ -n "$LOCK_TOKEN" ] \
            && [ "$(cat "$LOCK_DIR/token" 2>/dev/null || true)" = "$LOCK_TOKEN" ]; then
            rm -rf "$LOCK_DIR"
        fi
    fi
}
trap cleanup EXIT

is_lock_older_than() {
    local threshold="$1"
    python3 - "$LOCK_DIR" "$threshold" <<'PY'
import os, sys, time
lock_dir, max_age = sys.argv[1], float(sys.argv[2])
try:
    age = time.time() - os.path.getmtime(lock_dir)
except OSError:
    sys.exit(1)
sys.exit(0 if age >= max_age else 1)
PY
}

is_live_backup_holder() {
    local pid="$1"
    local recorded_cmd
    recorded_cmd=$(cat "$LOCK_DIR/cmd" 2>/dev/null || true)
    [ -n "$recorded_cmd" ] || recorded_cmd="backup_compose.sh"
    local cmdline
    cmdline=$(ps -ww -p "$pid" -o args= 2>/dev/null || ps -p "$pid" -o args= 2>/dev/null || true)
    python3 - "$pid" "$recorded_cmd" "$cmdline" "$LOCK_DIR" "$LOCK_MAX_AGE_SEC" <<'PY'
import os, shlex, sys, time
pid_s, recorded_cmd, cmdline, lock_dir, max_age_s = sys.argv[1:6]
try:
    pid = int(pid_s)
    if pid <= 0:
        sys.exit(1)
    os.kill(pid, 0)
except (ValueError, ProcessLookupError):
    sys.exit(1)
except PermissionError:
    pass

cmdline = cmdline.strip()
if cmdline:
    try:
        tokens = shlex.split(cmdline)
    except ValueError:
        tokens = cmdline.split()
    exe = os.path.basename(tokens[0]) if tokens else ""
    shells = {"sh", "bash", "dash", "zsh", "ksh"}
    is_backup = (
        exe == recorded_cmd
        or (exe in shells and any(os.path.basename(t) == recorded_cmd for t in tokens[1:]))
    )
    sys.exit(0 if is_backup else 1)

# `ps` could not read args (e.g. hidepid=2): fall back to LOCK_MAX_AGE_SEC.
try:
    age = time.time() - os.path.getmtime(lock_dir)
except OSError:
    sys.exit(1)
sys.exit(0 if age < float(max_age_s) else 1)
PY
}

record_lock_metadata() {
    LOCK_TOKEN="$$_$(date +%s)"
    LOCK_OWNED=1
    printf '%s\n' "$SCRIPT_NAME" > "$LOCK_DIR/cmd"
    printf '%s\n' "$LOCK_TOKEN" > "$LOCK_DIR/token"
    printf '%s\n' "$$" > "$LOCK_DIR/pid"
}

acquire_lock() {
    if mkdir "$LOCK_DIR" 2>/dev/null; then
        record_lock_metadata
        return 0
    fi
    local old_pid
    old_pid=$(cat "$LOCK_DIR/pid" 2>/dev/null || true)
    if [ -n "$old_pid" ] && ! is_live_backup_holder "$old_pid"; then
        log "WARN: removing stale backup lock from exited or reused PID $old_pid"
        rm -rf "$LOCK_DIR"
        if mkdir "$LOCK_DIR" 2>/dev/null; then
            record_lock_metadata
            return 0
        fi
    elif [ -z "$old_pid" ] && is_lock_older_than "$LOCK_ORPHAN_SEC"; then
        log "WARN: removing orphaned backup lock without PID file"
        rm -rf "$LOCK_DIR"
        if mkdir "$LOCK_DIR" 2>/dev/null; then
            record_lock_metadata
            return 0
        fi
    fi
    log "ERROR: another backup_compose.sh run holds $LOCK_DIR (PID ${old_pid:-unknown})"
    write_status_error "backup lock held by PID ${old_pid:-unknown}"
    exit 1
}

fail() {
    local msg="$1"
    log "ERROR: $msg"
    write_status_error "$msg"
    echo "backup_compose.sh: $msg" >&2
    exit 1
}

_compose_config_json() {
    # Run `docker compose config --format json` against the checkout's project
    # directory so overrides (`docker-compose.override.yml`), `env_file`, `.env`,
    # inline comments, and exported shell variables resolve identically to
    # Docker Compose itself.
    local project_dir="${COMPOSE_PROJECT_DIR:-}"
    if [ -z "$project_dir" ]; then
        local script_dir
        script_dir="$(cd "$(dirname "$0")" && pwd)"
        project_dir="$(cd "$script_dir/../.." && pwd)"
    fi
    local -a cmd=("$DOCKER_BIN" compose --project-directory "$project_dir")
    if [ "${COMPOSE_ENV_FILE+set}" = "set" ] && [ -n "$COMPOSE_ENV_FILE" ]; then
        if [ -r "$COMPOSE_ENV_FILE" ]; then
            cmd+=(--env-file "$COMPOSE_ENV_FILE")
        else
            cmd+=(--env-file /dev/null)
        fi
    fi
    if [ "$#" -gt 0 ]; then
        cmd+=("$@")
    fi
    cmd+=(config --format json)
    "${cmd[@]}" 2>/dev/null
}

redis_opted_in() {
    # Inspect effective `governance-mcp` environment from Compose config JSON.
    # Exit codes:
    #   0 = Redis opted in (or legacy Redis-first rollback requested)
    #   1 = Redis NOT opted in (safe to skip optional Redis snapshot)
    #   2 = Compose config inspection failed (caller MUST fail closed!)
    local compose_json py_rc=0
    if ! compose_json=$(_compose_config_json); then
        return 2
    fi
    printf '%s' "$compose_json" | python3 -c '
import json, sys

try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(2)
if not isinstance(data, dict):
    sys.exit(2)
services = data.get("services")
if not isinstance(services, dict):
    sys.exit(2)
svc = services.get("governance-mcp")
if not isinstance(svc, dict):
    sys.exit(2)

raw_env = svc.get("environment")
env: dict[str, str] = {}
if raw_env is None:
    pass
elif isinstance(raw_env, dict):
    for k, v in raw_env.items():
        if isinstance(k, str):
            env[k] = "" if v is None else str(v)
elif isinstance(raw_env, list):
    for item in raw_env:
        if not isinstance(item, str):
            continue
        if "=" in item:
            k, v = item.split("=", 1)
            env[k] = v
        else:
            env[item] = ""
else:
    sys.exit(2)

# Precedence matches src/cache/redis_client.py (_resolve_redis_enabled) +
# rollback safety (UNITARES_SESSION_MIRROR_APPLY=0):
raw_enabled = env.get("REDIS_ENABLED", "").strip().lower()
if raw_enabled:
    sys.exit(1 if raw_enabled in ("0", "false", "no", "off") else 0)

if env.get("REDIS_URL", "").strip() or env.get("REDIS_SENTINEL_HOSTS", "").strip():
    sys.exit(0)

mirror_apply = env.get("UNITARES_SESSION_MIRROR_APPLY", "").strip().lower()
if mirror_apply in ("0", "false", "no", "off"):
    sys.exit(0)

sys.exit(1)
' || py_rc=$?
    return "$py_rc"
}

redis_container_running() {
    [ -n "$REDIS_CONTAINER" ] || return 1
    local state
    state=$("$DOCKER_BIN" inspect -f '{{.State.Running}}' "$REDIS_CONTAINER" 2>/dev/null || true)
    [ "$state" = "true" ]
}

redis_container_exists() {
    # Exit codes:
    #   0 = Redis container exists (running or stopped)
    #   1 = Positively confirmed no such container
    #   2 = Docker inspection error (caller MUST fail closed)
    [ -n "$REDIS_CONTAINER" ] || return 1
    local out rc=0
    out=$("$DOCKER_BIN" inspect -f '{{.State.Running}}' "$REDIS_CONTAINER" 2>&1) || rc=$?
    if [ "$rc" -eq 0 ]; then
        return 0
    fi
    case "$(printf '%s' "$out" | tr '[:upper:]' '[:lower:]')" in
        *"no such object"*|*"no such container"*) return 1 ;;
        *) return 2 ;;
    esac
}

redis_storage_present() {
    # Inspect Compose `--profile redis` storage (named volumes + non-empty bind
    # mounts) for the `redis` service.
    # Exit codes:
    #   0 = At least one configured Redis volume or non-empty bind mount exists
    #   1 = Positively confirmed zero configured Redis volumes/non-empty bind mounts exist
    #   2 = Compose or Docker volume inspection failed (caller MUST fail closed)
    local project_dir="${COMPOSE_PROJECT_DIR:-}"
    if [ -z "$project_dir" ]; then
        local script_dir
        script_dir="$(cd "$(dirname "$0")" && pwd)"
        project_dir="$(cd "$script_dir/../.." && pwd)"
    fi
    local compose_json storage_lines=""
    if ! compose_json=$(_compose_config_json --profile redis); then
        return 2
    fi
    if ! storage_lines=$(
        printf '%s' "$compose_json" | python3 -c '
import json, os, sys

root = sys.argv[1]
try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(1)
if not isinstance(data, dict):
    sys.exit(1)
services = data.get("services")
if not isinstance(services, dict):
    sys.exit(1)
redis_svc = services.get("redis")
if not isinstance(redis_svc, dict):
    sys.exit(0)
project = str(data.get("name") or os.path.basename(root) or "unitares").strip()
top_vols = data.get("volumes") if isinstance(data.get("volumes"), dict) else {}
seen = set()
for item in (redis_svc.get("volumes") or []):
    if isinstance(item, dict):
        mtype = str(item.get("type") or "volume").strip().lower()
        src = item.get("source")
        if mtype == "tmpfs":
            continue
        elif mtype == "bind":
            kind = "bind"
        elif mtype == "volume":
            kind = "volume"
        else:
            sys.exit(1)
    elif isinstance(item, str):
        src = item.split(":", 1)[0].strip()
        if not src:
            continue
        kind = "bind" if (src.startswith("/") or src.startswith(".") or "/" in src) else "volume"
    else:
        continue
    if not isinstance(src, str) or not src:
        continue
    if kind == "volume":
        meta = top_vols.get(src)
        if isinstance(meta, dict) and isinstance(meta.get("name"), str) and meta["name"].strip():
            eff = meta["name"].strip()
        else:
            eff = f"{project}_{src}"
        entry = f"volume:{eff}"
    else:
        eff = src if os.path.isabs(src) else os.path.normpath(os.path.join(root, src))
        entry = f"bind:{eff}"
    if entry not in seen:
        seen.add(entry)
        print(entry)
' "$project_dir"
    ); then
        return 2
    fi

    local entry kind target vol_out vol_rc bind_rc
    while IFS= read -r entry; do
        [ -n "$entry" ] || continue
        kind="${entry%%:*}"
        target="${entry#*:}"
        if [ "$kind" = "volume" ]; then
            vol_rc=0
            vol_out=$("$DOCKER_BIN" volume inspect "$target" 2>&1) || vol_rc=$?
            if [ "$vol_rc" -eq 0 ]; then
                return 0
            fi
            case "$(printf '%s' "$vol_out" | tr '[:upper:]' '[:lower:]')" in
                *"no such volume"*) ;;
                *) return 2 ;;
            esac
        elif [ "$kind" = "bind" ]; then
            bind_rc=0
            python3 -c '
import os, sys
target = sys.argv[1]
if not os.path.exists(target):
    sys.exit(1)
real = os.path.realpath(target)
if os.path.isdir(real):
    sys.exit(0 if os.listdir(real) else 1)
sys.exit(0)
' "$target" || bind_rc=$?
            if [ "$bind_rc" -eq 0 ]; then
                return 0
            elif [ "$bind_rc" -gt 1 ]; then
                return 2
            fi
        fi
    done <<< "$storage_lines"
    return 1
}

pg_primary_reconciled() {
    # Query PostgreSQL core.runtime_state for session_primary_mode.
    # Exit codes:
    #   0 = session_primary_mode == 'postgres_reconciled'
    #   1 = table/row absent or different value (not reconciled)
    #   2 = PostgreSQL query failed (caller MUST fail closed)
    local out rc=0
    out=$("$DOCKER_BIN" exec -i "$PG_CONTAINER" psql -U "$PG_USER" -d "$DATABASE" \
        -v ON_ERROR_STOP=1 -Atqc \
        "SELECT CASE WHEN to_regclass('core.runtime_state') IS NULL THEN 'absent' ELSE COALESCE((SELECT value FROM core.runtime_state WHERE key = 'session_primary_mode'), 'absent') END;" \
        2>/dev/null) || rc=$?
    if [ "$rc" -ne 0 ]; then
        return 2
    fi
    out=$(printf '%s' "$out" | tr -d '[:space:]')
    if [ "$out" = "postgres_reconciled" ]; then
        return 0
    fi
    return 1
}

redis_cli() {
    if [ -n "${REDIS_PASSWORD:-}" ]; then
        "$DOCKER_BIN" exec -i -e "REDISCLI_AUTH=$REDIS_PASSWORD" "$REDIS_CONTAINER" redis-cli "$@"
    else
        "$DOCKER_BIN" exec -i "$REDIS_CONTAINER" redis-cli "$@"
    fi
}

verify_pg_dump() {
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

verify_redis_rdb() {
    local target="$1"
    python3 - "$target" <<'PY'
import sys
path = sys.argv[1]
try:
    with open(path, "rb") as fh:
        head = fh.read(9)
        fh.seek(0, 2)
        size = fh.tell()
        if size < 18:
            sys.exit(1)
        fh.seek(-9, 2)
        tail = fh.read(9)
except OSError:
    sys.exit(1)
ok = head[:5] == b"REDIS" and head[5:9].isdigit() and len(tail) == 9 and tail[0] == 0xFF
sys.exit(0 if ok else 1)
PY
}

verify_data_archive() {
    local target="$1"
    if ! gzip -t "$target" 2>/dev/null; then
        return 1
    fi
    python3 - "$target" <<'PY'
import sys, tarfile
try:
    with tarfile.open(sys.argv[1], "r:gz") as tf:
        names = tf.getnames()
except Exception:
    sys.exit(1)
ok = "data" in names or any(n.startswith("data/") for n in names)
sys.exit(0 if ok else 1)
PY
}

dump_postgres() {
    local out="$1"
    local attempt=1
    while [ "$attempt" -le "$DUMP_RETRIES" ]; do
        rm -f "${out}.tmp"
        if "$DOCKER_BIN" exec -i "$PG_CONTAINER" pg_isready -U "$PG_USER" -d "$DATABASE" >/dev/null 2>&1 \
            && (set -o pipefail; "$DOCKER_BIN" exec -i "$PG_CONTAINER" pg_dump -U "$PG_USER" "$DATABASE" | gzip > "${out}.tmp") \
            && verify_pg_dump "${out}.tmp"; then
            chmod 600 "${out}.tmp"
            mv "${out}.tmp" "$out"
            return 0
        fi
        rm -f "${out}.tmp"
        if [ "$attempt" -lt "$DUMP_RETRIES" ]; then
            log "WARN: pg_dump failed (attempt $attempt/$DUMP_RETRIES), retrying in ${DUMP_RETRY_SLEEP_SEC}s"
            sleep "$DUMP_RETRY_SLEEP_SEC"
        fi
        attempt=$((attempt + 1))
    done
    return 1
}

wait_redis_idle() {
    local elapsed=0
    while [ "$elapsed" -lt "$REDIS_BGSAVE_TIMEOUT_SEC" ]; do
        local info
        if ! info=$(redis_cli INFO persistence); then
            return 1
        fi
        info=$(printf '%s' "$info" | tr -d '\r')
        if printf '%s\n' "$info" | grep -q "^rdb_bgsave_in_progress:0$" \
            && ! printf '%s\n' "$info" | grep -q "^aof_rewrite_in_progress:1$"; then
            return 0
        fi
        sleep 1
        elapsed=$((elapsed + 1))
    done
    return 1
}

dump_redis() {
    local out="$1"
    if ! wait_redis_idle; then
        return 1
    fi

    local before_save now_sec
    if ! before_save=$(redis_cli LASTSAVE); then
        return 1
    fi
    before_save=$(printf '%s' "$before_save" | tr -d ' \t\r\n')
    if [ -z "$before_save" ]; then
        return 1
    fi
    now_sec=$(date +%s)
    if [ "$before_save" = "$now_sec" ]; then
        sleep 1
    fi

    local bgsave_out
    if ! bgsave_out=$(redis_cli BGSAVE 2>&1); then
        return 1
    fi
    bgsave_out=$(printf '%s' "$bgsave_out" | tr -d '\r')
    case "$bgsave_out" in
        *"Background saving started"*|*"Background saving scheduled"*) ;;
        *)
            log "ERROR: unexpected redis BGSAVE response: $bgsave_out"
            return 1
            ;;
    esac

    local elapsed=0
    while [ "$elapsed" -lt "$REDIS_BGSAVE_TIMEOUT_SEC" ]; do
        local after_save info
        if ! after_save=$(redis_cli LASTSAVE); then
            return 1
        fi
        after_save=$(printf '%s' "$after_save" | tr -d ' \t\r\n')
        if ! info=$(redis_cli INFO persistence); then
            return 1
        fi
        info=$(printf '%s' "$info" | tr -d '\r')
        if [ "$after_save" != "$before_save" ] \
            && printf '%s\n' "$info" | grep -q "^rdb_bgsave_in_progress:0$"; then
            if ! printf '%s\n' "$info" | grep -q "^rdb_last_bgsave_status:ok$"; then
                log "ERROR: Redis BGSAVE finished with non-ok rdb_last_bgsave_status"
                return 1
            fi
            break
        fi
        if printf '%s\n' "$info" | grep -q "^rdb_bgsave_in_progress:0$" \
            && printf '%s\n' "$info" | grep -q "^rdb_last_bgsave_status:err$"; then
            log "ERROR: Redis BGSAVE failed (rdb_last_bgsave_status:err)"
            return 1
        fi
        sleep 1
        elapsed=$((elapsed + 1))
    done

    if [ "$elapsed" -ge "$REDIS_BGSAVE_TIMEOUT_SEC" ]; then
        log "ERROR: timed out waiting for Redis LASTSAVE to advance"
        return 1
    fi

    local rdb_dir="/data"
    local rdb_name="dump.rdb"
    local cfg_dir cfg_name
    cfg_dir=$(redis_cli CONFIG GET dir 2>/dev/null | tr -d '\r' | sed -n '2p' || true)
    cfg_name=$(redis_cli CONFIG GET dbfilename 2>/dev/null | tr -d '\r' | sed -n '2p' || true)
    [ -n "$cfg_dir" ] && rdb_dir="$cfg_dir"
    [ -n "$cfg_name" ] && rdb_name="$cfg_name"

    if ! "$DOCKER_BIN" exec -i "$REDIS_CONTAINER" redis-check-rdb "${rdb_dir}/${rdb_name}" >/dev/null 2>&1; then
        log "ERROR: in-container redis-check-rdb failed for ${rdb_dir}/${rdb_name}"
        return 1
    fi
    if ! "$DOCKER_BIN" cp "${REDIS_CONTAINER}:${rdb_dir}/${rdb_name}" "${out}.tmp"; then
        log "ERROR: docker cp failed for Redis RDB"
        rm -f "${out}.tmp"
        return 1
    fi
    if ! verify_redis_rdb "${out}.tmp"; then
        log "ERROR: copied Redis snapshot failed REDIS header / EOF marker check"
        rm -f "${out}.tmp"
        return 1
    fi
    chmod 600 "${out}.tmp"
    mv "${out}.tmp" "$out"
    return 0
}

dump_governance_data() {
    local out="$1"
    # Stream /app/data from inside the container while skipping /app/data/hf in
    # place so multi-GB Hugging Face weights never touch host backup disk.
    if ! "$DOCKER_BIN" exec -i "$GOV_CONTAINER" python -c '
import os, sys, tarfile
root = "/app/data"
if not os.path.isdir(root):
    sys.exit(2)
def _skip_hf(ti):
    if ti.name == "data/hf" or ti.name.startswith("data/hf/"):
        return None
    return ti
with tarfile.open(fileobj=sys.stdout.buffer, mode="w:gz") as tf:
    tf.add(root, arcname="data", filter=_skip_hf)
' > "${out}.tmp"; then
        log "ERROR: streaming /app/data from $GOV_CONTAINER failed"
        rm -f "${out}.tmp"
        return 1
    fi
    if ! verify_data_archive "${out}.tmp"; then
        log "ERROR: governance-data archive failed integrity or root check"
        rm -f "${out}.tmp"
        return 1
    fi
    chmod 600 "${out}.tmp"
    mv "${out}.tmp" "$out"
    return 0
}

encrypt_stage_artifact() {
    local src="$1"
    if [ -z "$AGE_RECIPIENT" ] && [ -z "$AGE_RECIPIENT_FILE" ]; then
        printf '%s\n' "$src"
        return 0
    fi
    local out="${src}.age"
    if [ -n "$AGE_RECIPIENT_FILE" ]; then
        if ! "$AGE_BIN" -R "$AGE_RECIPIENT_FILE" -o "${out}.tmp" "$src"; then
            log "ERROR: age exited non-zero for $src"
            rm -f "${out}.tmp"
            return 1
        fi
    else
        if ! "$AGE_BIN" -r "$AGE_RECIPIENT" -o "${out}.tmp" "$src"; then
            log "ERROR: age exited non-zero for $src"
            rm -f "${out}.tmp"
            return 1
        fi
    fi
    if [ ! -s "${out}.tmp" ]; then
        log "ERROR: age produced empty output for $src"
        rm -f "${out}.tmp"
        return 1
    fi
    chmod 600 "${out}.tmp"
    mv "${out}.tmp" "$out"
    if [ "$BACKUP_KEEP_PLAINTEXT" = "0" ]; then
        rm -f "$src"
    fi
    printf '%s\n' "$out"
    return 0
}

write_manifest() {
    local manifest="$1"
    shift
    if ! python3 - "$manifest" "$@" <<'PY'
import hashlib, pathlib, sys
manifest = pathlib.Path(sys.argv[1])
lines = []
for raw in sys.argv[2:]:
    p = pathlib.Path(raw)
    digest = hashlib.sha256()
    with p.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1048576), b""):
            digest.update(chunk)
    lines.append(f"{digest.hexdigest()}  {p.name}\n")
manifest.write_text("".join(lines), encoding="utf-8")
PY
    then
        rm -f "$manifest"
        return 1
    fi
    if [ ! -s "$manifest" ]; then
        rm -f "$manifest"
        return 1
    fi
    chmod 600 "$manifest" || return 1
}

prune_series() {
    local pattern="$1"
    local files
    files=$(ls -1t "$BACKUP_DIR"/$pattern 2>/dev/null | tail -n +$((KEEP_COUNT + 1)) || true)
    if [ -n "$files" ]; then
        printf '%s\n' "$files" | xargs rm -f 2>/dev/null || true
    fi
}

# --- main ---

case "$KEEP_COUNT" in
    ''|*[!0-9]*|0) fail "KEEP_COUNT must be a positive integer (got '$KEEP_COUNT')" ;;
esac

if [ -n "$AGE_RECIPIENT" ] && [ -n "$AGE_RECIPIENT_FILE" ]; then
    fail "set AGE_RECIPIENT or AGE_RECIPIENT_FILE, not both"
fi
if [ -n "$AGE_RECIPIENT_FILE" ] && [ ! -r "$AGE_RECIPIENT_FILE" ]; then
    fail "AGE_RECIPIENT_FILE is not readable: $AGE_RECIPIENT_FILE"
fi
if [ "$BACKUP_KEEP_PLAINTEXT" = "0" ] && [ -z "$AGE_RECIPIENT" ] && [ -z "$AGE_RECIPIENT_FILE" ]; then
    fail "BACKUP_KEEP_PLAINTEXT=0 requires AGE_RECIPIENT or AGE_RECIPIENT_FILE"
fi
if [ "$PURGE_PRIOR_PLAINTEXT" = "1" ] && [ "$BACKUP_KEEP_PLAINTEXT" != "0" ]; then
    fail "PURGE_PRIOR_PLAINTEXT=1 requires AGE_RECIPIENT or AGE_RECIPIENT_FILE with BACKUP_KEEP_PLAINTEXT=0"
fi

acquire_lock
# Sweep any leftover staging dirs from a prior SIGKILL, OOM, or host reboot now
# that we hold the exclusive backup lock.
rm -rf "$BACKUP_DIR"/.stage_*
STAGE_DIR=$(mktemp -d "$BACKUP_DIR/.stage_${TIMESTAMP}_XXXXXX")

STAGE_PG="$STAGE_DIR/governance_${TIMESTAMP}.sql.gz"
STAGE_REDIS="$STAGE_DIR/redis_${TIMESTAMP}.rdb"
STAGE_DATA="$STAGE_DIR/governance_data_${TIMESTAMP}.tar.gz"

log "Starting Compose backup ($TIMESTAMP)"

if ! dump_postgres "$STAGE_PG"; then
    fail "PostgreSQL dump or verification failed"
fi
REDIS_CAPTURED=0
if redis_container_running; then
    if ! dump_redis "$STAGE_REDIS"; then
        fail "Redis BGSAVE or RDB verification failed"
    fi
    REDIS_CAPTURED=1
else
    redis_opt_rc=0
    redis_opted_in || redis_opt_rc=$?
    if [ "$redis_opt_rc" -eq 0 ]; then
        fail "Redis is opted in (REDIS_URL/REDIS_SENTINEL_HOSTS/REDIS_ENABLED/UNITARES_SESSION_MIRROR_APPLY=0) but container '${REDIS_CONTAINER:-<unset>}' is not running"
    elif [ "$redis_opt_rc" -ne 1 ]; then
        fail "could not inspect effective governance-mcp Redis configuration via 'docker compose config --format json'; refusing to skip Redis backup"
    else
        # Even when Redis is not opted in under the new defaults, a pre-cutover
        # deployment can still have a stopped Redis container or populated
        # redis-data volume/bind mount holding unmigrated sessions/OAuth state.
        # Only skip optional Redis when legacy container+storage are positively
        # absent OR PostgreSQL confirms session_primary_mode='postgres_reconciled'.
        redis_exists_rc=0
        redis_container_exists || redis_exists_rc=$?
        if [ "$redis_exists_rc" -gt 1 ]; then
            fail "could not inspect Redis container '${REDIS_CONTAINER:-<unset>}' state; refusing to skip Redis backup"
        fi
        redis_store_rc=0
        redis_storage_present || redis_store_rc=$?
        if [ "$redis_store_rc" -gt 1 ]; then
            fail "could not inspect Compose Redis volume/bind storage; refusing to skip Redis backup"
        fi
        if [ "$redis_exists_rc" -eq 0 ] || [ "$redis_store_rc" -eq 0 ]; then
            pg_rec_rc=0
            pg_primary_reconciled || pg_rec_rc=$?
            if [ "$pg_rec_rc" -eq 0 ]; then
                log "Stopped Redis container or legacy Redis storage detected, but PostgreSQL core.runtime_state confirms session_primary_mode='postgres_reconciled'; skipping optional Redis snapshot"
            elif [ "$pg_rec_rc" -eq 1 ]; then
                fail "stopped Redis container or legacy Redis storage detected without PostgreSQL core.runtime_state session_primary_mode='postgres_reconciled'; migrate and retire legacy Redis state (e.g. './scripts/unitares update') or start Redis before running backup"
            else
                fail "could not verify PostgreSQL core.runtime_state reconciliation while stopped Redis container or legacy Redis storage exists; refusing to skip Redis backup"
            fi
        else
            log "Redis container '${REDIS_CONTAINER:-<unset>}' and legacy Redis storage are absent; skipping optional Redis snapshot"
        fi
    fi
fi
if ! dump_governance_data "$STAGE_DATA"; then
    fail "governance-data archive failed"
fi

if ! STAGE_PG_OUT=$(encrypt_stage_artifact "$STAGE_PG"); then
    fail "age encryption failed for PostgreSQL dump"
fi
STAGE_REDIS_OUT=""
if [ "$REDIS_CAPTURED" = "1" ]; then
    if ! STAGE_REDIS_OUT=$(encrypt_stage_artifact "$STAGE_REDIS"); then
        fail "age encryption failed for Redis RDB"
    fi
fi
if ! STAGE_DATA_OUT=$(encrypt_stage_artifact "$STAGE_DATA"); then
    fail "age encryption failed for governance-data archive"
fi

STAGE_MANIFEST="$STAGE_DIR/manifest_${TIMESTAMP}.sha256"
MANIFEST_ITEMS=("$STAGE_PG_OUT")
if [ -n "$STAGE_REDIS_OUT" ]; then
    MANIFEST_ITEMS+=("$STAGE_REDIS_OUT")
fi
MANIFEST_ITEMS+=("$STAGE_DATA_OUT")
if ! write_manifest "$STAGE_MANIFEST" "${MANIFEST_ITEMS[@]}"; then
    fail "SHA-256 manifest generation failed"
fi

# Run off-site upload BEFORE publishing into $BACKUP_DIR so a failing sync
# never leaves a fresh governance_*.sql.gz in $BACKUP_DIR that satisfies
# check_governance_backup_health.sh's mtime fallback.
if [ -n "$BACKUP_SYNC_CMD" ]; then
    log "Running BACKUP_SYNC_CMD"
    if ! BACKUP_DIR="$BACKUP_DIR" \
        BACKUP_STAGE_DIR="$STAGE_DIR" \
        PG_BACKUP="$STAGE_PG_OUT" \
        REDIS_BACKUP="$STAGE_REDIS_OUT" \
        REDIS_BACKUP_INCLUDED="$REDIS_CAPTURED" \
        DATA_BACKUP="$STAGE_DATA_OUT" \
        MANIFEST_FILE="$STAGE_MANIFEST" \
        sh -c "$BACKUP_SYNC_CMD"; then
        fail "BACKUP_SYNC_CMD failed"
    fi
fi

# Publish all staged files into $BACKUP_DIR only after capture, encryption, and sync succeeded.
for staged_item in "$STAGE_DIR"/*; do
    [ -e "$staged_item" ] || continue
    chmod 600 "$staged_item"
    mv "$staged_item" "$BACKUP_DIR/$(basename "$staged_item")"
done
rmdir "$STAGE_DIR"
STAGE_DIR=""

PG_FINAL="$BACKUP_DIR/$(basename "$STAGE_PG_OUT")"
REDIS_FINAL=""
if [ -n "$STAGE_REDIS_OUT" ]; then
    REDIS_FINAL="$BACKUP_DIR/$(basename "$STAGE_REDIS_OUT")"
fi
DATA_FINAL="$BACKUP_DIR/$(basename "$STAGE_DATA_OUT")"
MANIFEST_FINAL="$BACKUP_DIR/$(basename "$STAGE_MANIFEST")"

TS_ISO=$(date -u +%Y-%m-%dT%H:%M:%SZ)
printf '%s\n' "$TS_ISO" > "${LAST_SUCCESS_FILE}.tmp.$$"
mv "${LAST_SUCCESS_FILE}.tmp.$$" "$LAST_SUCCESS_FILE"
write_status_ok "$PG_FINAL" "$REDIS_FINAL" "$DATA_FINAL" "$MANIFEST_FINAL"
COMPLETED_OK=1
if [ -n "$REDIS_FINAL" ]; then
    log "Backup complete + verified: $PG_FINAL, $REDIS_FINAL, $DATA_FINAL"
else
    log "Backup complete + verified (Redis skipped/not running): $PG_FINAL, $DATA_FINAL"
fi

if [ "$BACKUP_KEEP_PLAINTEXT" = "0" ] && [ "$PURGE_PRIOR_PLAINTEXT" = "1" ]; then
    rm -f "$BACKUP_DIR"/governance_*.sql.gz \
          "$BACKUP_DIR"/redis_*.rdb \
          "$BACKUP_DIR"/governance_data_*.tar.gz 2>/dev/null \
        || log "WARN: could not remove one or more prior plaintext dumps"
else
    prune_series "governance_*.sql.gz"
    prune_series "redis_*.rdb"
    prune_series "governance_data_*.tar.gz"
fi
prune_series "governance_*.sql.gz.age"
prune_series "redis_*.rdb.age"
prune_series "governance_data_*.tar.gz.age"
prune_series "manifest_*.sha256"

if [ -f "$LOG" ] && [ "$(wc -l < "$LOG")" -gt 200 ]; then
    tail -200 "$LOG" > "${LOG}.tmp.$$" && mv "${LOG}.tmp.$$" "$LOG"
fi

exit 0
