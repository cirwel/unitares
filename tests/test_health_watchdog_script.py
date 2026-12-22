"""scripts/ops/health_watchdog.sh, run for real against a stubbed curl and roster.

The fleet wrapper alerts when the same `FAIL <name> — ...` line appears on two
checks in a row; WARN lines never alert. On 2026-12-21 the server logged
thousands of pool-exhaustion timeouts while this check, which read only
`database.status`, reported nothing, and a governance probe that failed was
also logged as "no probe declares role=governance".
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "ops" / "health_watchdog.sh"

GOV = "UNITARES governance MCP\thttp://127.0.0.1:8767/health\t200\tgovernance"
OTHER = "Gateway\thttp://127.0.0.1:8768/health\t200\t"

FAKE_CURL = r"""#!/bin/bash
url="${@: -1}"
port=$(printf '%s' "$url" | sed -E 's#^[a-z]+://[^:/]+:([0-9]+).*#\1#')
for a in "$@"; do
  if [ "$a" = "-w" ]; then v="FAKE_CODE_$port"; printf '%s' "${!v:-200}"; exit 0; fi
done
printf '%s' "$FAKE_BODY"
"""

FAKE_CATALOG = """import os, sys
if sys.argv[1:] == ["--health-probes"]:
    print(os.environ["FAKE_ROSTER"])
"""


@pytest.fixture
def run(tmp_path):
    root = tmp_path / "repo"
    (root / "scripts" / "ops").mkdir(parents=True)
    (root / "scripts" / "dev").mkdir(parents=True)
    shutil.copy(SCRIPT, root / "scripts" / "ops" / "health_watchdog.sh")
    (root / "scripts" / "dev" / "ports_catalog.py").write_text(FAKE_CATALOG)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text(FAKE_CURL)
    curl.chmod(0o755)
    log = tmp_path / "health.log"

    def _run(*, roster=(GOV, OTHER), database=None, codes=None) -> str:
        body = json.dumps({"status": "ok", "database": database or {}})
        env = {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "HOME": str(tmp_path),
            "UNITARES_HEALTH_LOG": str(log),
            "UNITARES_PYTHON": shutil.which("python3") or "python3",
            "FAKE_ROSTER": "\n".join(roster),
            "FAKE_BODY": body,
        }
        env.update({f"FAKE_CODE_{port}": code for port, code in (codes or {}).items()})
        log.unlink(missing_ok=True)
        subprocess.run(["bash", str(root / "scripts" / "ops" / "health_watchdog.sh")],
                       env=env, check=True, capture_output=True, timeout=60)
        return log.read_text() if log.exists() else ""

    return _run


def connected(size: int, idle: int, top: int = 25) -> dict:
    return {"status": "connected", "pool_size": size, "pool_idle": idle, "pool_max": top}


def test_a_healthy_server_logs_nothing(run):
    assert run(database=connected(6, 6)) == ""


def test_a_saturated_pool_is_a_failure_the_wrapper_counts(run):
    log = run(database=connected(25, 0))
    assert "] FAIL governance db pool — " in log
    assert "saturated" in log


def test_a_busy_pool_with_free_connections_is_not_a_failure(run):
    assert run(database=connected(25, 3)) == ""


def test_a_small_pool_with_nothing_idle_is_not_saturated(run):
    assert run(database=connected(4, 0)) == ""


def test_a_disconnected_database_is_a_failure_the_wrapper_counts(run):
    log = run(database={"status": "error"})
    assert "] FAIL governance db pool — error" in log


@pytest.mark.parametrize("status", ["", "\n", None])
def test_an_empty_or_missing_status_is_a_failure(run, status):
    log = run(database={"status": status, "pool_size": 6, "pool_idle": 6, "pool_max": 25})
    assert "] FAIL governance db pool — unknown" in log


def test_a_failed_governance_probe_is_not_reported_as_a_missing_role(run):
    log = run(codes={"8767": "000"}, database=connected(6, 6))
    assert "FAIL UNITARES governance MCP — HTTP 000" in log
    assert "no probe declares role=governance" not in log


def test_a_roster_without_a_governance_probe_is_reported(run):
    log = run(roster=(OTHER,), database=connected(6, 6))
    assert "no probe declares role=governance" in log
