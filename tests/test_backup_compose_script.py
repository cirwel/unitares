"""Hermetic tests for scripts/ops/backup_compose.sh."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
BACKUP_SCRIPT = ROOT / "scripts" / "ops" / "backup_compose.sh"
HEALTH_SCRIPT = ROOT / "scripts" / "ops" / "check_governance_backup_health.sh"


def _write_fake_docker(bin_dir: Path, state_dir: Path) -> Path:
    fake_docker = bin_dir / "fake-docker"
    fake_docker.write_text(
        f"""#!/usr/bin/env python3
import io, json, os, re, sys, tarfile
from pathlib import Path

state = Path({str(state_dir)!r})
args = sys.argv[1:]

if args[0] == "compose" and "config" in args and "--format" in args:
    if os.environ.get("FAKE_COMPOSE_CONFIG_FAIL") == "1":
        sys.stderr.write("compose config failed\\n")
        sys.exit(1)
    if "--profile" in args and os.environ.get("FAKE_REDIS_STORAGE_CONFIG_FAIL") == "1":
        sys.stderr.write("compose profile config failed\\n")
        sys.exit(1)
    override_json = os.environ.get("FAKE_COMPOSE_CONFIG_JSON")
    if override_json:
        print(override_json)
        sys.exit(0)
    env_file = None
    if "--env-file" in args:
        env_file = args[args.index("--env-file") + 1]
    file_vars = {{}}
    if env_file and env_file != "/dev/null" and Path(env_file).is_file():
        for raw_line in Path(env_file).read_text(encoding="utf-8", errors="replace").splitlines():
            m = re.match(r"^\\s*(?:export\\s+)?([A-Za-z_][A-Za-z0-9_]*)\\s*=(.*)$", raw_line)
            if not m:
                continue
            k, raw = m.group(1), m.group(2).lstrip()
            if not raw or raw.startswith("#"):
                file_vars[k] = ""
            elif raw[0] in ("'", '"'):
                q = raw[0]
                end = raw.find(q, 1)
                file_vars[k] = raw[1:end] if end != -1 else raw[1:]
            else:
                file_vars[k] = re.sub(r"\\s+#.*$", "", raw).strip()
    resolved = {{}}
    for k in ("REDIS_URL", "REDIS_SENTINEL_HOSTS", "REDIS_ENABLED", "UNITARES_SESSION_MIRROR_APPLY"):
        if k in os.environ:
            resolved[k] = os.environ[k]
        elif k in file_vars:
            resolved[k] = file_vars[k]
        else:
            resolved[k] = ""
    payload = {{"name": "unitares", "services": {{"governance-mcp": {{"environment": resolved}}}}}}
    if "--profile" in args:
        payload["services"]["redis"] = {{
            "volumes": [{{"type": "volume", "source": "redis-data", "target": "/data"}}]
        }}
        payload["volumes"] = {{"redis-data": {{"name": "unitares_redis-data"}}}}
    print(json.dumps(payload))
    sys.exit(0)

if args[0] == "volume" and len(args) >= 3 and args[1] == "inspect":
    vol_mode = os.environ.get("FAKE_REDIS_VOLUME_EXISTS", "0")
    if vol_mode == "1":
        print(json.dumps([{{"Name": args[2], "CreatedAt": "2026-12-27T01:00:00Z"}}]))
        sys.exit(0)
    if vol_mode == "err":
        sys.stderr.write("Cannot connect to Docker daemon\\n")
        sys.exit(1)
    sys.stderr.write(f"Error: No such volume: {{args[2]}}\\n")
    sys.exit(1)

if args[0] == "inspect":
    running_mode = os.environ.get("FAKE_REDIS_RUNNING", "true")
    if running_mode == "missing":
        sys.stderr.write("Error: No such object: unitares-redis\\n")
        sys.exit(1)
    if running_mode == "inspect_err":
        sys.stderr.write("Cannot connect to Docker daemon\\n")
        sys.exit(1)
    print(running_mode)
    sys.exit(0)

if args[0] == "exec":
    idx = 1
    while idx < len(args) and args[idx].startswith("-"):
        if args[idx] == "-e":
            idx += 2
        else:
            idx += 1
    container = args[idx]
    cmd = args[idx + 1 :]
    if cmd[0] == "pg_isready":
        sys.exit(0)
    if cmd[0] == "psql":
        rec_mode = os.environ.get("FAKE_PG_RECONCILED", "0")
        if rec_mode == "err":
            sys.stderr.write("psql connection error\\n")
            sys.exit(1)
        print("postgres_reconciled" if rec_mode == "1" else "absent")
        sys.exit(0)
    if cmd[0] == "pg_dump":
        mode = os.environ.get("FAKE_PG_MODE", "ok")
        if mode == "truncated":
            sys.stdout.write("-- partial SQL dump without completion trailer\\n")
            sys.exit(0)
        if mode == "fail":
            sys.exit(1)
        sys.stdout.write(
            "-- PostgreSQL database dump\\n"
            "SELECT 1;\\n"
            "-- PostgreSQL database dump complete\\n"
        )
        sys.exit(0)
    if cmd[0] == "redis-cli":
        rcmd = cmd[1:]
        lastsave_file = state / "lastsave"
        if not lastsave_file.exists():
            lastsave_file.write_text("1700000000")
        if rcmd == ["LASTSAVE"]:
            print(lastsave_file.read_text().strip())
            sys.exit(0)
        if rcmd == ["BGSAVE"]:
            if os.environ.get("FAKE_REDIS_MODE") == "err":
                print("Background saving started")
                sys.exit(0)
            lastsave_file.write_text(str(int(lastsave_file.read_text().strip()) + 5))
            print("Background saving started")
            sys.exit(0)
        if rcmd == ["INFO", "persistence"]:
            status = "err" if os.environ.get("FAKE_REDIS_MODE") == "err" else "ok"
            print(f"rdb_bgsave_in_progress:0\\r\\naof_rewrite_in_progress:0\\r\\nrdb_last_bgsave_status:{{status}}\\r\\n")
            sys.exit(0)
        if rcmd[:2] == ["CONFIG", "GET"]:
            key = rcmd[2]
            val = "/data" if key == "dir" else "dump.rdb"
            print(f"{{key}}\\n{{val}}")
            sys.exit(0)
    if cmd[0] == "redis-check-rdb":
        if os.environ.get("FAKE_REDIS_RDB_MODE") == "corrupt_crc":
            sys.exit(1)
        sys.exit(0)
    if cmd[0] == "python":
        data_mode = os.environ.get("FAKE_DATA_MODE", "ok")
        if data_mode == "fail":
            sys.exit(2)
        if data_mode == "empty":
            with tarfile.open(fileobj=sys.stdout.buffer, mode="w:gz"):
                pass
            sys.exit(0)
        app_data = state / "fake_app_data"
        (app_data / "secrets").mkdir(parents=True, exist_ok=True)
        (app_data / "secrets" / "continuity_token_secret").write_text("secret-seed")
        (app_data / "hf" / "models--BAAI--bge-m3").mkdir(parents=True, exist_ok=True)
        (app_data / "hf" / "models--BAAI--bge-m3" / "weights.bin").write_bytes(b"x" * 1024)
        # Execute the streamed script against fake_app_data instead of /app/data.
        snippet = cmd[2].replace('"/app/data"', repr(str(app_data)))
        exec(compile(snippet, "<container-python>", "exec"), {{}})
        sys.exit(0)
    sys.exit(2)

if args[0] == "cp":
    src, dst = args[1], Path(args[2])
    if src.endswith("/dump.rdb"):
        rdb_mode = os.environ.get("FAKE_REDIS_RDB_MODE", "ok")
        if rdb_mode == "cp_fail":
            sys.exit(1)
        if rdb_mode == "truncated":
            dst.write_bytes(b"REDIS0011partial-without-eof")
            sys.exit(0)
        # Valid RDB: 9-byte header + payload + 0xFF EOF opcode + 8-byte CRC64 footer.
        dst.write_bytes(b"REDIS0011\\xfe\\x00\\xff" + b"\\x00" * 8)
        sys.exit(0)
    sys.exit(3)

sys.exit(4)
""",
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)
    return fake_docker


def _run_backup(tmp_path: Path, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    bin_dir = tmp_path / "bin"
    state_dir = tmp_path / "state"
    backup_dir = tmp_path / "backups"
    bin_dir.mkdir(exist_ok=True)
    state_dir.mkdir(exist_ok=True)
    fake_docker = _write_fake_docker(bin_dir, state_dir)

    env = {
        **os.environ,
        "DOCKER_BIN": str(fake_docker),
        "BACKUP_DIR": str(backup_dir),
        "DUMP_RETRIES": "1",
        "DUMP_RETRY_SLEEP_SEC": "0",
        "REDIS_BGSAVE_TIMEOUT_SEC": "3",
    }
    for key in (
        "AGE_RECIPIENT",
        "AGE_RECIPIENT_FILE",
        "BACKUP_KEEP_PLAINTEXT",
        "PURGE_PRIOR_PLAINTEXT",
        "BACKUP_SYNC_CMD",
        "REDIS_URL",
        "REDIS_SENTINEL_HOSTS",
        "REDIS_ENABLED",
        "UNITARES_SESSION_MIRROR_APPLY",
        "COMPOSE_ENV_FILE",
        "COMPOSE_PROJECT_DIR",
        "FAKE_COMPOSE_CONFIG_FAIL",
        "FAKE_COMPOSE_CONFIG_JSON",
        "FAKE_REDIS_STORAGE_CONFIG_FAIL",
        "FAKE_REDIS_VOLUME_EXISTS",
        "FAKE_PG_RECONCILED",
    ):
        env.pop(key, None)
    env["COMPOSE_ENV_FILE"] = str(tmp_path / "nonexistent.env")
    if extra_env:
        env.update(extra_env)

    return subprocess.run(
        ["bash", str(BACKUP_SCRIPT)],
        cwd="/",  # Prove cron invocation outside repo cwd works.
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _run_health(backup_dir: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["bash", str(HEALTH_SCRIPT)],
        env={**os.environ, "BACKUP_DIR": str(backup_dir)},
        capture_output=True,
        text=True,
        check=False,
    )


def test_backup_compose_captures_all_three_stores_and_satisfies_health_check(tmp_path: Path):
    res = _run_backup(tmp_path)
    assert res.returncode == 0, res.stderr

    backup_dir = tmp_path / "backups"
    pg_files = list(backup_dir.glob("governance_*.sql.gz"))
    redis_files = list(backup_dir.glob("redis_*.rdb"))
    data_files = list(backup_dir.glob("governance_data_*.tar.gz"))
    manifests = list(backup_dir.glob("manifest_*.sha256"))

    assert len(pg_files) == 1
    assert len(redis_files) == 1
    assert len(data_files) == 1
    assert len(manifests) == 1

    for artifact in (*pg_files, *redis_files, *data_files, *manifests):
        mode = stat.S_IMODE(artifact.stat().st_mode)
        assert mode == 0o600, f"{artifact.name} expected 0600, got {oct(mode)}"

    with tarfile.open(data_files[0], "r:gz") as tar:
        names = tar.getnames()
    assert "data/secrets/continuity_token_secret" in names
    assert not any(n.startswith("data/hf") for n in names), names

    status = json.loads((backup_dir / "last_backup_status.json").read_text())
    assert status["status"] == "ok"
    assert status["file"] == str(pg_files[0])

    health = _run_health(backup_dir)
    assert health.returncode == 0, health.stderr


def test_backup_compose_rejects_truncated_pg_dump(tmp_path: Path):
    res = _run_backup(tmp_path, {"FAKE_PG_MODE": "truncated"})
    assert res.returncode != 0

    backup_dir = tmp_path / "backups"
    assert not (backup_dir / "last_backup_success.txt").exists()
    assert list(backup_dir.glob("governance_*.sql.gz")) == []
    status = json.loads((backup_dir / "last_backup_status.json").read_text())
    assert status["status"] == "error"
    assert _run_health(backup_dir).returncode != 0


def test_backup_compose_rejects_failed_redis_bgsave_and_health_check_fails(tmp_path: Path):
    """First-ever run failing after Postgres must not leave a staged .sql.gz
    behind in $BACKUP_DIR that fools check_governance_backup_health.sh."""
    res = _run_backup(tmp_path, {"FAKE_REDIS_MODE": "err"})
    assert res.returncode != 0

    backup_dir = tmp_path / "backups"
    assert not (backup_dir / "last_backup_success.txt").exists()
    assert list(backup_dir.glob("governance_*.sql.gz")) == []
    status = json.loads((backup_dir / "last_backup_status.json").read_text())
    assert status["status"] == "error"
    assert _run_health(backup_dir).returncode != 0


def test_backup_compose_rejects_truncated_redis_rdb(tmp_path: Path):
    for bad_rdb in ("truncated", "corrupt_crc"):
        sub = tmp_path / bad_rdb
        sub.mkdir()
        res = _run_backup(sub, {"FAKE_REDIS_RDB_MODE": bad_rdb})
        assert res.returncode != 0

        backup_dir = sub / "backups"
        assert list(backup_dir.glob("redis_*.rdb")) == []
        assert list(backup_dir.glob("governance_*.sql.gz")) == []
        assert _run_health(backup_dir).returncode != 0


def test_backup_compose_rejects_governance_data_failure(tmp_path: Path):
    for bad_mode in ("fail", "empty"):
        sub = tmp_path / bad_mode
        sub.mkdir()
        res = _run_backup(sub, {"FAKE_DATA_MODE": bad_mode})
        assert res.returncode != 0
        backup_dir = sub / "backups"
        assert list(backup_dir.glob("governance_data_*.tar.gz")) == []
        assert list(backup_dir.glob("governance_*.sql.gz")) == []
        assert _run_health(backup_dir).returncode != 0


def test_backup_compose_recipient_encryption_defaults_to_removing_plaintext(tmp_path: Path):
    """Setting AGE_RECIPIENT_FILE without BACKUP_KEEP_PLAINTEXT must omit
    plaintext dumps from $BACKUP_DIR by default while still passing health checks."""
    fake_age = tmp_path / "fake-age"
    fake_age.write_text(
        """#!/usr/bin/env python3
import pathlib, sys
args = sys.argv[1:]
out = pathlib.Path(args[args.index("-o") + 1])
src = pathlib.Path(args[-1])
out.write_bytes(b"AGE-ENCRYPTED:" + src.read_bytes())
""",
        encoding="utf-8",
    )
    fake_age.chmod(0o755)
    pub = tmp_path / "backup.agekey.pub"
    pub.write_text("age1examplepublicrecipientkey\n", encoding="utf-8")

    # Pre-seed a plaintext dump from an earlier unencrypted run: by default,
    # turning on age emits no NEW plaintext while preserving prior restore points
    # until the operator verifies decryption and opts into PURGE_PRIOR_PLAINTEXT=1.
    preexisting = tmp_path / "backups"
    preexisting.mkdir(parents=True, exist_ok=True)
    (preexisting / "governance_20250101_000000.sql.gz").write_bytes(b"old-plain")
    (preexisting / "redis_20250101_000000.rdb").write_bytes(b"old-rdb")
    (preexisting / "governance_data_20250101_000000.tar.gz").write_bytes(b"old-tar")

    res = _run_backup(
        tmp_path,
        {
            "AGE_BIN": str(fake_age),
            "AGE_RECIPIENT_FILE": str(pub),
        },
    )
    assert res.returncode == 0, res.stderr

    backup_dir = tmp_path / "backups"
    assert [p.name for p in backup_dir.glob("*.sql.gz")] == ["governance_20250101_000000.sql.gz"]
    assert len(list(backup_dir.glob("governance_*.sql.gz.age"))) == 1
    assert len(list(backup_dir.glob("redis_*.rdb.age"))) == 1
    assert len(list(backup_dir.glob("governance_data_*.tar.gz.age"))) == 1
    assert _run_health(backup_dir).returncode == 0

    purge = _run_backup(
        tmp_path,
        {
            "AGE_BIN": str(fake_age),
            "AGE_RECIPIENT_FILE": str(pub),
            "PURGE_PRIOR_PLAINTEXT": "1",
        },
    )
    assert purge.returncode == 0, purge.stderr
    assert list(backup_dir.glob("*.sql.gz")) == []
    assert list(backup_dir.glob("*.rdb")) == []
    assert list(backup_dir.glob("*.tar.gz")) == []


def test_backup_compose_rejects_partial_age_failure(tmp_path: Path):
    """If age writes partial output and exits non-zero, the run fails without
    publishing partial ciphertext or marking status ok."""
    bad_age = tmp_path / "bad-age"
    bad_age.write_text(
        """#!/usr/bin/env python3
import pathlib, sys
args = sys.argv[1:]
out = pathlib.Path(args[args.index("-o") + 1])
out.write_bytes(b"PARTIAL-TRUNCATED-AGE")
sys.exit(1)
""",
        encoding="utf-8",
    )
    bad_age.chmod(0o755)
    pub = tmp_path / "backup.agekey.pub"
    pub.write_text("age1examplepublicrecipientkey\n", encoding="utf-8")

    res = _run_backup(
        tmp_path,
        {
            "AGE_BIN": str(bad_age),
            "AGE_RECIPIENT_FILE": str(pub),
        },
    )
    assert res.returncode != 0
    backup_dir = tmp_path / "backups"
    assert list(backup_dir.glob("*.age")) == []
    assert list(backup_dir.glob("*.sql.gz")) == []
    assert _run_health(backup_dir).returncode != 0


def test_backup_compose_recovers_orphaned_empty_lock_and_rejects_keep_zero_without_age(tmp_path: Path):
    no_age = tmp_path / "no_age"
    no_age.mkdir()
    bad = _run_backup(no_age, {"BACKUP_KEEP_PLAINTEXT": "0"})
    assert bad.returncode != 0
    assert "requires AGE_RECIPIENT" in bad.stderr

    orphan = tmp_path / "orphan"
    (orphan / "backups" / ".backup.lock").mkdir(parents=True)
    # Simulate a leftover crashed .stage_* directory containing plaintext.
    stale_stage = orphan / "backups" / ".stage_20260101_000000_aaaaaa"
    stale_stage.mkdir(parents=True)
    (stale_stage / "governance_20260101_000000.sql.gz").write_bytes(b"stale")
    ok = _run_backup(orphan, {"LOCK_ORPHAN_SEC": "0"})
    assert ok.returncode == 0, ok.stderr
    assert not stale_stage.exists()

    # Simulate PID reuse after reboot: live PID (this pytest process) whose command
    # line is not backup_compose.sh must be reclaimed rather than blocking forever.
    reused = tmp_path / "reused_pid"
    reused_lock = reused / "backups" / ".backup.lock"
    reused_lock.mkdir(parents=True)
    (reused_lock / "pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
    ok_reused = _run_backup(reused)
    assert ok_reused.returncode == 0, ok_reused.stderr

    # Conversely, a live shell holder running backup_compose.sh must NOT be
    # reclaimed, and its in-flight .stage_* directory must remain untouched.
    held = tmp_path / "held_live"
    held_script = held / "backup_compose.sh"
    held.mkdir(parents=True)
    held_script.write_text("#!/usr/bin/env bash\nsleep 30\n", encoding="utf-8")
    held_script.chmod(0o755)
    holder = subprocess.Popen(["bash", str(held_script)])
    try:
        held_lock = held / "backups" / ".backup.lock"
        held_lock.mkdir(parents=True)
        (held_lock / "pid").write_text(f"{holder.pid}\n", encoding="utf-8")
        (held_lock / "cmd").write_text("backup_compose.sh\n", encoding="utf-8")
        (held_lock / "token").write_text(f"{holder.pid}_1\n", encoding="utf-8")
        inflight_stage = held / "backups" / ".stage_inflight"
        inflight_stage.mkdir(parents=True)

        blocked = _run_backup(held)
        assert blocked.returncode != 0
        assert held_lock.exists(), "contending run must not delete live holder's lock"
        assert inflight_stage.exists(), "contending run must not sweep live holder's stage dir"
        status = json.loads((held / "backups" / "last_backup_status.json").read_text())
        assert status["status"] == "error"
        assert "backup lock held by PID" in status["detail"]
    finally:
        holder.terminate()
        holder.wait(timeout=5)


def test_backup_compose_rejects_purge_without_age_and_empty_manifest_failure(tmp_path: Path):
    purge_no_age = tmp_path / "purge_no_age"
    purge_no_age.mkdir()
    bad_purge = _run_backup(purge_no_age, {"PURGE_PRIOR_PLAINTEXT": "1"})
    assert bad_purge.returncode != 0
    assert "PURGE_PRIOR_PLAINTEXT=1 requires AGE_RECIPIENT" in bad_purge.stderr

    # Simulate disk full inside write_manifest after creating an empty .sha256 file:
    # if write_manifest failed to check python3 exit status / non-empty output,
    # trailing `chmod 600` would return 0 and publish an empty manifest.
    site_dir = tmp_path / "site_hook"
    site_dir.mkdir()
    (site_dir / "sitecustomize.py").write_text(
        """import pathlib
_orig = pathlib.Path.write_text
def _boom(self, data, *args, **kwargs):
    if self.name.startswith("manifest_") and self.name.endswith(".sha256"):
        self.open("wb").close()
        raise OSError("simulated disk full during manifest write")
    return _orig(self, data, *args, **kwargs)
pathlib.Path.write_text = _boom
""",
        encoding="utf-8",
    )
    manifest_fail = tmp_path / "manifest_fail"
    manifest_fail.mkdir()
    res = _run_backup(manifest_fail, {"PYTHONPATH": str(site_dir)})
    assert res.returncode != 0
    backup_dir = manifest_fail / "backups"
    assert list(backup_dir.glob("manifest_*.sha256")) == []
    assert list(backup_dir.glob("governance_*.sql.gz")) == []
    status = json.loads((backup_dir / "last_backup_status.json").read_text())
    assert status["status"] == "error"


def test_backup_compose_lock_token_preservation_and_empty_ps_age_fallback(tmp_path: Path):
    # 1. If a displaced run's lock token no longer matches .backup.lock/token,
    # its EXIT cleanup must NOT delete the successor's lock directory.
    token_case = tmp_path / "token_case"
    token_case.mkdir()
    displaced = _run_backup(
        token_case,
        {
            "BACKUP_SYNC_CMD": 'printf "successor_token\\n" > "$BACKUP_DIR/.backup.lock/token"; exit 1',
        },
    )
    assert displaced.returncode != 0
    assert (token_case / "backups" / ".backup.lock").exists()

    # 2. When `ps` returns empty args (e.g. hidepid=2), LOCK_MAX_AGE_SEC decides
    # whether a live PID holds the lock (age < max) or is reclaimed (age >= max).
    empty_ps_bin = tmp_path / "empty_ps_bin"
    empty_ps_bin.mkdir()
    fake_ps = empty_ps_bin / "ps"
    fake_ps.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
    fake_ps.chmod(0o755)
    patched_path = f"{empty_ps_bin}:{os.environ.get('PATH', '')}"

    young = tmp_path / "empty_ps_young"
    young_lock = young / "backups" / ".backup.lock"
    young_lock.mkdir(parents=True)
    (young_lock / "pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
    blocked = _run_backup(young, {"PATH": patched_path, "LOCK_MAX_AGE_SEC": "3600"})
    assert blocked.returncode != 0
    assert young_lock.exists()

    expired = tmp_path / "empty_ps_expired"
    expired_lock = expired / "backups" / ".backup.lock"
    expired_lock.mkdir(parents=True)
    (expired_lock / "pid").write_text(f"{os.getpid()}\n", encoding="utf-8")
    reclaimed = _run_backup(expired, {"PATH": patched_path, "LOCK_MAX_AGE_SEC": "0"})
    assert reclaimed.returncode == 0, reclaimed.stderr


def test_backup_compose_rejects_failing_sync_cmd_in_plaintext_mode(tmp_path: Path):
    """A failing BACKUP_SYNC_CMD in plaintext mode must not publish a .sql.gz
    into $BACKUP_DIR that satisfies check_governance_backup_health.sh."""
    res = _run_backup(tmp_path, {"BACKUP_SYNC_CMD": "exit 1"})
    assert res.returncode != 0
    backup_dir = tmp_path / "backups"
    assert list(backup_dir.glob("governance_*.sql.gz")) == []
    assert _run_health(backup_dir).returncode != 0


def test_backup_compose_skips_optional_redis_when_container_absent_or_reconciled(tmp_path: Path):
    """When Redis is not deployed (container + storage absent) OR stopped/lingering
    storage has already been reconciled into PostgreSQL (session_primary_mode=
    'postgres_reconciled'), backup_compose.sh skips Redis cleanly and emits a
    verified PG + data backup + 2-entry manifest."""
    for label, extra in (
        ("absent_container_and_volume", {"FAKE_REDIS_RUNNING": "missing", "FAKE_REDIS_MODE": "err"}),
        (
            "stopped_container_reconciled",
            {"FAKE_REDIS_RUNNING": "false", "FAKE_PG_RECONCILED": "1", "FAKE_REDIS_MODE": "err"},
        ),
        (
            "lingering_volume_reconciled",
            {
                "FAKE_REDIS_RUNNING": "missing",
                "FAKE_REDIS_VOLUME_EXISTS": "1",
                "FAKE_PG_RECONCILED": "1",
                "FAKE_REDIS_MODE": "err",
            },
        ),
    ):
        sub = tmp_path / label
        sub.mkdir()
        res = _run_backup(sub, extra)
        assert res.returncode == 0, res.stderr

        backup_dir = sub / "backups"
        pg_files = list(backup_dir.glob("governance_*.sql.gz"))
        redis_files = list(backup_dir.glob("redis_*.rdb"))
        data_files = list(backup_dir.glob("governance_data_*.tar.gz"))
        manifests = list(backup_dir.glob("manifest_*.sha256"))

        assert len(pg_files) == 1
        assert redis_files == []
        assert len(data_files) == 1
        assert len(manifests) == 1

        manifest_lines = [line for line in manifests[0].read_text().splitlines() if line.strip()]
        assert len(manifest_lines) == 2
        assert all("redis_" not in line for line in manifest_lines)

        status = json.loads((backup_dir / "last_backup_status.json").read_text())
        assert status["status"] == "ok"
        assert status["redis_file"] == ""
        assert _run_health(backup_dir).returncode == 0

    # Also verify age-encrypted mode skips optional Redis cleanly without failing encryption.
    enc_sub = tmp_path / "no_redis_age"
    enc_sub.mkdir()
    fake_age = enc_sub / "fake-age"
    fake_age.write_text(
        """#!/usr/bin/env python3
import pathlib, sys
args = sys.argv[1:]
out = pathlib.Path(args[args.index("-o") + 1])
src = pathlib.Path(args[-1])
out.write_bytes(b"AGE-ENCRYPTED:" + src.read_bytes())
""",
        encoding="utf-8",
    )
    fake_age.chmod(0o755)
    pub = enc_sub / "backup.agekey.pub"
    pub.write_text("age1examplepublicrecipientkey\n", encoding="utf-8")

    enc_res = _run_backup(
        enc_sub,
        {
            "FAKE_REDIS_RUNNING": "missing",
            "AGE_BIN": str(fake_age),
            "AGE_RECIPIENT_FILE": str(pub),
        },
    )
    assert enc_res.returncode == 0, enc_res.stderr
    enc_dir = enc_sub / "backups"
    assert len(list(enc_dir.glob("governance_*.sql.gz.age"))) == 1
    assert list(enc_dir.glob("redis_*")) == []
    assert len(list(enc_dir.glob("governance_data_*.tar.gz.age"))) == 1
    assert _run_health(enc_dir).returncode == 0


def test_backup_compose_fails_closed_on_unreconciled_stopped_redis_or_legacy_storage(tmp_path: Path):
    """Codex [P1] (7365f7f16): when Redis is not opted in under the new defaults
    but a stopped Redis container or legacy redis-data volume/bind mount exists
    WITHOUT PostgreSQL core.runtime_state session_primary_mode='postgres_reconciled'
    (or when container/volume/PG inspection fails), backup_compose.sh MUST fail
    closed rather than omitting unmigrated legacy Redis state from a status=ok backup."""
    bind_dir = tmp_path / "legacy_redis_bind"
    bind_dir.mkdir()
    (bind_dir / "dump.rdb").write_bytes(b"REDIS0011")
    bind_cfg = json.dumps(
        {
            "name": "unitares",
            "services": {
                "governance-mcp": {"environment": {"REDIS_URL": "", "REDIS_ENABLED": ""}},
                "redis": {"volumes": [{"type": "bind", "source": str(bind_dir), "target": "/data"}]},
            },
            "volumes": {},
        }
    )

    cases = (
        ("stopped_unreconciled", {"FAKE_REDIS_RUNNING": "false", "FAKE_PG_RECONCILED": "0"}, "postgres_reconciled"),
        (
            "volume_unreconciled",
            {"FAKE_REDIS_RUNNING": "missing", "FAKE_REDIS_VOLUME_EXISTS": "1", "FAKE_PG_RECONCILED": "0"},
            "postgres_reconciled",
        ),
        (
            "bind_unreconciled",
            {"FAKE_REDIS_RUNNING": "missing", "FAKE_COMPOSE_CONFIG_JSON": bind_cfg, "FAKE_PG_RECONCILED": "0"},
            "postgres_reconciled",
        ),
        (
            "stopped_pg_query_err",
            {"FAKE_REDIS_RUNNING": "false", "FAKE_PG_RECONCILED": "err"},
            "could not verify PostgreSQL core.runtime_state",
        ),
        ("inspect_err", {"FAKE_REDIS_RUNNING": "inspect_err"}, "could not inspect Redis container"),
        ("volume_inspect_err", {"FAKE_REDIS_RUNNING": "missing", "FAKE_REDIS_VOLUME_EXISTS": "err"}, "could not inspect Compose Redis volume/bind storage"),
        (
            "storage_cfg_err",
            {"FAKE_REDIS_RUNNING": "missing", "FAKE_REDIS_STORAGE_CONFIG_FAIL": "1"},
            "could not inspect Compose Redis volume/bind storage",
        ),
    )
    for label, extra, expected_err in cases:
        sub = tmp_path / label
        sub.mkdir()
        res = _run_backup(sub, extra)
        assert res.returncode != 0, f"{label}: expected failure, got 0"
        assert expected_err in res.stderr, f"{label}: stderr={res.stderr!r}"
        backup_dir = sub / "backups"
        assert list(backup_dir.glob("governance_*.sql.gz")) == []
        status = json.loads((backup_dir / "last_backup_status.json").read_text())
        assert status["status"] == "error"
        assert _run_health(backup_dir).returncode != 0


@pytest.mark.parametrize(
    "opt_in_env",
    [
        {"REDIS_URL": "redis://redis:6379/0"},
        {"REDIS_ENABLED": "1"},
        {"UNITARES_SESSION_MIRROR_APPLY": "0"},
    ],
    ids=["redis_url", "redis_enabled", "rollback_apply_0"],
)
def test_backup_compose_fails_closed_when_redis_opted_in_but_container_down(
    tmp_path: Path, opt_in_env: dict[str, str]
):
    """Claude #8: When Redis is opted in via env or .env (or rollback mode),
    a stopped/missing Redis container must fail the backup closed instead of
    writing status=ok."""
    res = _run_backup(tmp_path, {"FAKE_REDIS_RUNNING": "false", **opt_in_env})
    assert res.returncode != 0
    assert "Redis is opted in" in res.stderr
    backup_dir = tmp_path / "backups"
    assert list(backup_dir.glob("governance_*.sql.gz")) == []
    status = json.loads((backup_dir / "last_backup_status.json").read_text())
    assert status["status"] == "error"
    assert _run_health(backup_dir).returncode != 0


def test_backup_compose_reads_redis_opt_in_from_compose_env_file(tmp_path: Path):
    env_file = tmp_path / ".env"
    env_file.write_text("REDIS_URL=redis://redis:6379/0\n", encoding="utf-8")
    res = _run_backup(
        tmp_path,
        {"FAKE_REDIS_RUNNING": "missing", "COMPOSE_ENV_FILE": str(env_file)},
    )
    assert res.returncode != 0
    assert "Redis is opted in" in res.stderr

    # Round-8 Codex #2: exported empty REDIS_URL="" overrides .env's REDIS_URL
    # (matching Docker Compose shell precedence), so optional Redis is skipped.
    override_dir = tmp_path / "empty_override"
    override_dir.mkdir()
    ok = _run_backup(
        override_dir,
        {
            "FAKE_REDIS_RUNNING": "missing",
            "COMPOSE_ENV_FILE": str(env_file),
            "REDIS_URL": "",
        },
    )
    assert ok.returncode == 0, ok.stderr
    status = json.loads((override_dir / "backups" / "last_backup_status.json").read_text())
    assert status["status"] == "ok"
    assert status["redis_file"] == ""

    # Round-14 Codex #1: inline `# comment` on REDIS_ENABLED=0 in `.env` must be
    # stripped cleanly (not treated as truthy non-"0"!), skipping optional Redis.
    comment_dir = tmp_path / "inline_comment"
    comment_dir.mkdir()
    comment_env = comment_dir / ".env"
    comment_env.write_text(
        "REDIS_URL=redis://redis:6379/0 # legacy\n"
        "REDIS_ENABLED=0 # disable optional Redis\n",
        encoding="utf-8",
    )
    ok_comment = _run_backup(
        comment_dir,
        {
            "FAKE_REDIS_RUNNING": "missing",
            "COMPOSE_ENV_FILE": str(comment_env),
        },
    )
    assert ok_comment.returncode == 0, ok_comment.stderr
    status_comment = json.loads((comment_dir / "backups" / "last_backup_status.json").read_text())
    assert status_comment["status"] == "ok"
    assert status_comment["redis_file"] == ""


def test_backup_compose_explicit_redis_enabled_zero_overrides_apply_zero(tmp_path: Path):
    """Opus #2: Explicit REDIS_ENABLED=0 takes precedence over
    UNITARES_SESSION_MIRROR_APPLY=0 and REDIS_URL (consistent with
    redis_client.py and scripts/unitares), so backups skip optional Redis."""
    res = _run_backup(
        tmp_path,
        {
            "FAKE_REDIS_RUNNING": "missing",
            "REDIS_ENABLED": "0",
            "REDIS_URL": "redis://redis:6379/0",
            "UNITARES_SESSION_MIRROR_APPLY": "0",
        },
    )
    assert res.returncode == 0, res.stderr
    backup_dir = tmp_path / "backups"
    status = json.loads((backup_dir / "last_backup_status.json").read_text())
    assert status["status"] == "ok"
    assert status["redis_file"] == ""
    assert _run_health(backup_dir).returncode == 0


def test_backup_compose_sync_cmd_exports_redis_backup_included_flag(tmp_path: Path):
    """Claude #6: BACKUP_SYNC_CMD receives REDIS_BACKUP_INCLUDED=0 with empty
    REDIS_BACKUP when Redis is skipped, and REDIS_BACKUP_INCLUDED=1 with a real
    path when Redis is captured."""
    skipped_dir = tmp_path / "sync_skipped"
    skipped_dir.mkdir()
    skipped_out = skipped_dir / "sync_env.txt"
    r_skip = _run_backup(
        skipped_dir,
        {
            "FAKE_REDIS_RUNNING": "missing",
            "BACKUP_SYNC_CMD": f'printf "INC=%s\\nREDIS=%s\\n" "$REDIS_BACKUP_INCLUDED" "$REDIS_BACKUP" > "{skipped_out}"',
        },
    )
    assert r_skip.returncode == 0, r_skip.stderr
    assert skipped_out.read_text() == "INC=0\nREDIS=\n"

    cap_dir = tmp_path / "sync_captured"
    cap_dir.mkdir()
    cap_out = cap_dir / "sync_env.txt"
    r_cap = _run_backup(
        cap_dir,
        {
            "BACKUP_SYNC_CMD": f'printf "INC=%s\\nREDIS=%s\\n" "$REDIS_BACKUP_INCLUDED" "$REDIS_BACKUP" > "{cap_out}"',
        },
    )
    assert r_cap.returncode == 0, r_cap.stderr
    lines = dict(line.split("=", 1) for line in cap_out.read_text().splitlines())
    assert lines["INC"] == "1"
    assert "redis_" in lines["REDIS"]


def test_backup_compose_reads_effective_compose_overrides_and_fails_closed_on_config_error(tmp_path: Path):
    """Round-20 Codex #2: backup_compose.sh must read effective governance-mcp
    environment via `docker compose config --format json` so overrides /
    env_file opt-ins are caught even when `.env` omits them, and compose config
    failures fail closed instead of silently skipping Redis."""
    # 1. Override / env_file sets REDIS_ENABLED=1 (or APPLY=0) even with empty `.env` -> fails closed!
    for label, env_payload in (
        ("override_redis_enabled", {"REDIS_ENABLED": "1"}),
        ("override_apply_zero_list", ["UNITARES_SESSION_MIRROR_APPLY=0"]),
    ):
        sub = tmp_path / label
        sub.mkdir()
        cfg = json.dumps({"services": {"governance-mcp": {"environment": env_payload}}})
        res = _run_backup(
            sub,
            {
                "FAKE_REDIS_RUNNING": "missing",
                "FAKE_COMPOSE_CONFIG_JSON": cfg,
            },
        )
        assert res.returncode != 0
        assert "Redis is opted in" in res.stderr
        assert list((sub / "backups").glob("governance_*.sql.gz")) == []

    # 2. `docker compose config --format json` failure -> fails closed (never skips Redis silently)!
    cfg_fail = tmp_path / "compose_cfg_fail"
    cfg_fail.mkdir()
    res_fail = _run_backup(
        cfg_fail,
        {
            "FAKE_REDIS_RUNNING": "missing",
            "FAKE_COMPOSE_CONFIG_FAIL": "1",
        },
    )
    assert res_fail.returncode != 0
    assert "docker compose config --format json" in res_fail.stderr
    assert list((cfg_fail / "backups").glob("governance_*.sql.gz")) == []
    status = json.loads((cfg_fail / "backups" / "last_backup_status.json").read_text())
    assert status["status"] == "error"

    # 3. Real `docker compose` check (when docker CLI is installed): an override
    #    file setting UNITARES_SESSION_MIRROR_APPLY=0 via `env_file` is caught
    #    even with an empty `.env`!
    import shutil

    real_docker = shutil.which("docker")
    if real_docker and subprocess.run([real_docker, "compose", "version"], capture_output=True).returncode == 0:
        proj = tmp_path / "real_compose_override"
        proj.mkdir()
        (proj / "docker-compose.yml").write_text(
            "services:\n"
            "  governance-mcp:\n"
            "    image: alpine:latest\n"
            "    environment:\n"
            "      REDIS_URL: ${REDIS_URL:-}\n"
            "      REDIS_ENABLED: ${REDIS_ENABLED:-}\n",
            encoding="utf-8",
        )
        (proj / "extra.env").write_text("UNITARES_SESSION_MIRROR_APPLY=0\n", encoding="utf-8")
        (proj / "docker-compose.override.yml").write_text(
            "services:\n"
            "  governance-mcp:\n"
            "    env_file:\n"
            "      - extra.env\n",
            encoding="utf-8",
        )
        (proj / ".env").write_text("", encoding="utf-8")

        # Delegate `compose` to real docker while mocking inspect/exec/cp.
        wrapper_dir = tmp_path / "hybrid_bin"
        wrapper_dir.mkdir()
        hybrid_inner = tmp_path / "hybrid_inner"
        hybrid_inner.mkdir()
        hybrid_state = tmp_path / "hybrid_state"
        hybrid_state.mkdir()
        real_override_run = tmp_path / "real_override_run"
        real_override_run.mkdir()
        fake_docker = _write_fake_docker(hybrid_inner, hybrid_state)
        hybrid = wrapper_dir / "hybrid-docker"
        hybrid.write_text(
            f"#!/bin/sh\n"
            f'if [ "$1" = "compose" ]; then exec "{real_docker}" "$@"; fi\n'
            f'exec "{fake_docker}" "$@"\n',
            encoding="utf-8",
        )
        hybrid.chmod(0o755)
        res_real = _run_backup(
            real_override_run,
            {
                "DOCKER_BIN": str(hybrid),
                "FAKE_REDIS_RUNNING": "missing",
                "COMPOSE_PROJECT_DIR": str(proj),
                "COMPOSE_ENV_FILE": str(proj / ".env"),
            },
        )
        assert res_real.returncode != 0
        assert "Redis is opted in" in res_real.stderr
