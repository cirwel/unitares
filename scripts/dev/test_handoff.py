"""Run a trusted local test or check its last result without running it again."""

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import stat
import sys

from scripts.eval.completion_check import (
    LocalTest, MET, evaluate_claim, parse_contract, _valid_local_id,
)


# Keep the ID and literal argv compatible with existing explicit receipts.
_PROFILES = {
    "completion": (
        ("python3", "-m", "pytest", "tests/test_completion_check.py", "-q", "--no-cov"),
        ("scripts/eval/completion_check.py", "src/outcome_corroboration.py",
         "pyproject.toml", "tests/conftest.py", "tests/test_completion_check.py",
         "tests/completion_check/synthetic-task-v0.json"),
    ),
}


@contextmanager
def _receipt(check_id, write):
    """Lock one check across execution. A killed writer leaves no reusable pass."""
    import fcntl

    directory = Path.cwd()
    for name in (".unitares", "test-results"):
        directory /= name
        if write:
            directory.mkdir(mode=0o700, exist_ok=True)
        if directory.is_symlink() or not directory.is_dir():
            raise OSError("missing or invalid local test directory")
    path = directory / (hashlib.sha256(check_id.encode()).hexdigest() + ".json")
    flags = os.O_RDWR | os.O_CREAT if write else os.O_RDONLY
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "r+" if write else "r", encoding="utf-8") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError("expected a private regular result file")
        lock = fcntl.LOCK_EX if write else fcntl.LOCK_SH
        fcntl.flock(fd, lock | fcntl.LOCK_NB)
        if write:
            os.fchmod(fd, 0o600)
            stream.truncate(0)
            os.fsync(fd)
        yield stream


def _check(test, check_id, stream):
    data = stream.read(4097)
    if not data:
        raise ValueError("incomplete test run")
    if len(data) > 4096:
        raise ValueError("oversized test result")
    item = json.loads(data)
    if (
        not isinstance(item, dict)
        or set(item) != {"kind", "tool", "summary", "exit_code", "observed_at"}
        or item["kind"] != "test" or item["tool"] != "local-test"
        or type(item["exit_code"]) is not int
        or not isinstance(item["summary"], str)
        or not isinstance(item["observed_at"], str)
    ):
        raise ValueError("invalid local test result")
    record = {"type": "checkin", "id": "local", "at": item["observed_at"],
              "recent_tool_results": [item]}
    marker = {"type": "recovery", "id": "now", "at": datetime.now(timezone.utc).isoformat()}
    checks = parse_contract({"checks": [{"id": check_id, "tool_kinds": ["test"]}]})
    report = evaluate_claim(checks, [record, marker], marker, local_tests={check_id: test})
    result = report["checks"][0]
    return {"check": check_id, "status": result["status"], "why": result["why"],
            "observed_at": item["observed_at"]}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, epilog="For --id, supply --file PATH ... -- COMMAND [ARG ...].")
    parser.add_argument("mode", choices=("run", "check"))
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--id", help="one stable ID per explicit test")
    source.add_argument("--profile", choices=_PROFILES, help="use the built-in command and inputs")
    parser.add_argument("--file", action="append", help="relative input path, repeatable")
    argv = sys.argv[1:] if argv is None else argv
    split = argv.index("--") if "--" in argv else len(argv)
    args = parser.parse_args(argv[:split])
    if os.name != "posix":
        parser.error("local test handoff requires POSIX file locks")
    check_id = args.profile or args.id
    if args.profile:
        if args.file or split != len(argv):
            parser.error("--profile cannot be combined with --file or --")
        command, files = _PROFILES[args.profile]
    else:
        if not _valid_local_id(check_id) or not args.file or not argv[split + 1:]:
            parser.error("provide a valid check ID, --file and -- COMMAND [ARG ...]")
        command, files = tuple(argv[split + 1:]), tuple(args.file)
    write = args.mode == "run"
    try:
        test = LocalTest(Path.cwd(), command, files)
        with _receipt(check_id, write) as stream:
            if write:
                item = test.run(check_id)
                json.dump(item, stream)
                stream.flush()
                os.fsync(stream.fileno())
                code = item["exit_code"]
                return code if code >= 0 else 128 - code
            result = _check(test, check_id, stream)
    except (OSError, ValueError) as exc:
        print(f"test handoff unavailable: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result))
    return 0 if result["status"] == MET else 1


if __name__ == "__main__":
    sys.exit(main())
