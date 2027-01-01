"""Portable workspace maps operate offline on approved links only."""

import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from unitares_sdk import registry, studies
from unitares_sdk.registry import Registry
from unitares_sdk.workspace import Brief, Workspace

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX workspace")


def spec(*links):
    return dict(
        version=1,
        workspace="lab",
        studies=[
            dict(id="test-A", title="Reliability across clients", links=list(links)),
            dict(id="test-B", title="Other", links=[dict(path="other", kind="repo")]),
        ],
    )


def sample(tmp_path):
    root = tmp_path / "project"
    (root / "repo").mkdir(parents=True)
    reports = root / "results"
    reports.mkdir()
    (reports / "result").write_bytes(b"evidence")
    expected = hashlib.sha256(b"evidence").hexdigest()
    Workspace(reports).save(
        Brief(
            goal="Goal", progress="Observed", next_action="Verify", sources=["result"]
        ),
        offline=True,
    )
    with studies.track(reports, "test-A", "one"):
        (reports / "one").write_bytes(b"selected")
    with studies.track(reports, "test-B", "other-report"):
        (reports / "other-report").write_bytes(b"unselected")
    plan = spec(
        dict(path="repo", kind="repo"),
        dict(path="results", kind="evidence", reports={"result": expected}),
        dict(path="results", kind="brief"),
        dict(path="results", kind="runs"),
    )
    manifest = tmp_path / "map.json"
    manifest.write_text(json.dumps(plan))
    return root, manifest


def test_match_without_member_io_and_relocate(tmp_path, monkeypatch):
    root, path = sample(tmp_path)
    book = Registry.load(path)
    moved = root.rename(tmp_path / "new root")
    with monkeypatch.context() as m:
        m.setattr(registry, "_directory", lambda *a: pytest.fail("opened member"))
        result = book.find("clients RELIABILITY")
        assert result == dict(
            workspace="lab",
            inspected=False,
            matches=[
                dict(
                    id="test-A",
                    title="Reliability across clients",
                    kinds=["brief", "evidence", "repo", "runs"],
                )
            ],
        )
    assert not book.find(study="test-a")["matches"]
    with pytest.raises(ValueError):
        book.find(root=moved)
    original = registry._digest

    def scoped(directory, name):
        assert name != "other-report"
        return original(directory, name)

    monkeypatch.setattr(registry, "_digest", scoped)
    row = book.find(study="test-A", root=moved)["matches"][0]
    assert str(tmp_path) not in str(row) and "other-report" not in str(row)
    assert not row["needs_review"] and row["links"][2]["progress"] == "Observed"
    assert len(row["runs"]) == 1 and row["runs"][0]["checks"] == {"one": "unchanged"}
    (moved / "results" / "result").write_text("edit")
    (moved / "results" / "one").unlink()
    row = book.find(study="test-A", root=moved)["matches"][0]
    assert row["needs_review"] and row["links"][1]["checks"]["result"] == "changed"
    assert row["runs"][0]["checks"]["one"] == "missing"


@pytest.mark.parametrize(
    "bad",
    ["/absolute", "../elsewhere", "one/../two", "one//two", "./one", "bad\\part", ""],
)
def test_invalid_boundaries(bad):
    for link in [
        dict(kind="repo", path=bad),
        dict(kind="evidence", path="base", reports={bad: None}),
    ]:
        with pytest.raises(ValueError):
            Registry.model_validate(spec(link))


def test_ambiguous_or_bad_map(tmp_path):
    data = spec(dict(kind="repo", path="."))
    for version in (2, True, "1"):
        with pytest.raises(ValueError):
            Registry.model_validate(dict(data, version=version))
    with pytest.raises(ValueError):
        Registry.model_validate(dict(data, studies=data["studies"] * 2))
    with pytest.raises(ValueError):
        Registry.parse(b'{"version":1,' + json.dumps(data).encode()[1:])
    with pytest.raises(ValueError):
        Registry.parse(b" " * (registry._MAX_MAP + 1))
    target = tmp_path / "real"
    target.write_text(json.dumps(data))
    alias = tmp_path / "alias"
    alias.symlink_to(target)
    with pytest.raises(OSError):
        Registry.load(alias)


def test_broken_links_and_duplicated_attempt_stay_visible(tmp_path):
    root, path = sample(tmp_path)
    doc = json.loads(path.read_text())
    shutil.copytree(root / "results", root / "copy")
    (root / "escape").symlink_to(root / "results")
    links = doc["studies"][0]["links"]
    links.extend(
        [
            dict(kind="runs", path="copy"),
            dict(kind="brief", path="escape"),
            dict(kind="repo", path="missing"),
        ]
    )
    book = Registry.model_validate(doc)
    row = book.find(study="test-A", root=root)["matches"][0]
    assert len(row["runs"]) == 1 and row["needs_review"]
    assert all("error" in item for item in row["links"][-3:])
    assert "duplicate" in row["links"][-3]["error"]
    assert row["runs"][0]["duplicate_paths"] == ["results", "copy"]
    assert row["runs"][0]["outcome"] == "disputed"
    assert not row["runs"][0]["checks"]


def test_open_failed_incomplete_and_unverified(tmp_path, monkeypatch):
    root, path = sample(tmp_path)
    data = json.loads(path.read_text())
    data["studies"][0]["links"][1]["reports"]["result"] = None
    book = Registry.model_validate(data)
    run = studies.start(root / "results", "test-A")
    studies.finish(root / "results", run.id, "failed")
    studies.start(root / "results", "test-A")
    row = book.find(study="test-A", root=root)["matches"][0]
    assert row["needs_review"] and row["links"][1]["checks"]["result"] == "unverified"
    assert {run["outcome"] for run in row["runs"]} == {"completed", "failed", None}
    monkeypatch.setattr(registry, "_MAX_ATTEMPTS", 1)
    row = book.find(study="test-A", root=root)["matches"][0]
    assert row["needs_review"] and "error" in row["links"][-1]


def test_cli_json_and_miss(tmp_path):
    root, path = sample(tmp_path)
    cmd = [
        sys.executable,
        "-I",
        "-c",
        "import sys,runpy;sys.path.insert(0,sys.argv.pop(1));runpy.run_module('unitares_sdk.registry',run_name='__main__',alter_sys=True)",
        str(Path(registry.__file__).parents[1]),
        str(path),
        "--json",
    ]
    for args, code in [
        (["--study", "test-A", "--inspect", str(root)], 0),
        (["--study", "absent"], 1),
        (["--inspect", str(root)], 2),
    ]:
        result = subprocess.run(
            cmd + args, cwd=tmp_path, capture_output=True, text=True
        )
        assert result.returncode == code, result.stderr
        if code != 2:
            assert json.loads(result.stdout)["inspected"] == (code == 0)


def test_no_matching_attempt_is_explicit(tmp_path):
    root, path = sample(tmp_path)
    doc = json.loads(path.read_text())
    doc["studies"][0]["id"] = "new"
    row = Registry.model_validate(doc).find(study="new", root=root)["matches"][0]
    assert row["needs_review"] and row["links"][-1]["matched_attempts"] == 0
    doc["studies"][0]["links"][-1]["allow_empty"] = True
    assert not Registry.model_validate(doc).find(study="new", root=root)["matches"][0][
        "needs_review"
    ]


def test_standalone_registry_preserves_marker_hint(tmp_path):
    from unitares_sdk.workspace_agent import server

    root, path = sample(tmp_path)
    for directory, expected in [
        (root, "No local workspace markers found."),
        (root / "results", "Local workspace found."),
    ]:
        instructions = server(directory, registry=path).instructions
        assert instructions.startswith(expected)
        assert "workspace_find" in instructions and "workspace_status" in instructions
