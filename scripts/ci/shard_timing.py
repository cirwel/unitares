"""Record pytest phase time by file, without test parameters or captured output."""

from __future__ import annotations

import json
import sys
import time
from collections import defaultdict
from pathlib import Path


def pytest_addoption(parser):
    parser.addoption("--shard-timings", type=Path, help="Write successful per-file totals as JSON")


def pytest_configure(config):
    destination = config.getoption("--shard-timings")
    if destination:
        config.pluginmanager.register(Timings(destination))


class Timings:
    def __init__(self, destination: Path):
        self.destination = destination
        self.started = time.monotonic()
        self.seconds: dict[str, float] = defaultdict(float)

    def pytest_runtest_logreport(self, report):
        # setup and teardown include fixture work. Collection and runner
        # provisioning are intentionally outside these file weights.
        self.seconds[report.nodeid.partition("::")[0]] += report.duration

    def pytest_sessionfinish(self, session, exitstatus):
        if exitstatus != 0:
            return
        data = {
            "python": f"{sys.version_info.major}.{sys.version_info.minor}",
            "session_seconds": time.monotonic() - self.started,
            "seconds": dict(sorted(self.seconds.items())),
        }
        try:
            self.destination.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            print(f"Could not save optional shard timings: {exc}", file=sys.stderr)
