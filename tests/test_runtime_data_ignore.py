"""Check the publication exceptions documented in data/README.md."""

import os
import subprocess
from pathlib import Path


def test_runtime_data_is_ignored_by_default():
    private = {
        "data/new-export.json",
        "data/new-run/observations.csv",
        "data/.env.example",
        "data/v7-fhat/corpus/sample.parquet",
        "data/v7-fhat/observations.json",
        "data/v7-fhat/fit/run.jsonl",
        "data/v7-fhat/fit/new_script.py",
        "data/v7-fhat/fit/.env.local.py",
        "data/v7-fhat/sql/dump.sql",
        "data/v7-fhat/figures/preview.png",
    }
    root = Path(__file__).resolve().parents[1]
    public = subprocess.check_output(
        ["git", "ls-files", "--", "data/"], cwd=root, text=True
    ).splitlines()
    assert "data/README.md" in public
    assert private.isdisjoint(public)
    # Test this checkout's rules even for tracked files, independent of global ignores.
    result = subprocess.run(
        ["git", "-c", f"core.excludesFile={os.devnull}", "check-ignore", "--no-index", "--stdin"],
        cwd=root,
        input="\n".join([*public, *sorted(private)]) + "\n",
        text=True,
        capture_output=True,
        check=True,
    )
    assert set(result.stdout.splitlines()) == private
