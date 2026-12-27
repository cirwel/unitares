"""deploy-orchestrator.sh must name every file the launch profiles depend on.

The deploy script skips the restart, and the deployment inventory calls the
service current, when nothing in its RUNTIME_PATHS changed. A dependency
missing from that list leaves the orchestrator on old code with no warning.
"""
from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GENERATOR = Path("scripts/ops/orchestrator-profiles.py")


def _runtime_paths() -> list[str]:
    return subprocess.run(
        ["bash", str(ROOT / "scripts/ops/deploy-orchestrator.sh"), "--runtime-paths"],
        check=True, capture_output=True, text=True, timeout=30, env={"PATH": "/usr/bin:/bin"},
    ).stdout.split()


def _repo_imports(path: Path) -> set[Path]:
    """Repository files that ``path`` imports, at any depth in the file."""
    names: set[str] = set()
    for node in ast.walk(ast.parse((ROOT / path).read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            package = path.parent.parts
            base = ".".join(package[: len(package) - node.level + 1]) if node.level else ""
            module = ".".join(part for part in (base, node.module) if part)
            names.add(module)
            names.update(f"{module}.{alias.name}" for alias in node.names)
    found = set()
    for name in names:
        stem = Path(*name.split("."))
        for candidate in (stem.with_suffix(".py"), stem / "__init__.py"):
            if (ROOT / candidate).is_file():
                found.add(candidate)
    return found


def _generator_closure() -> set[Path]:
    seen: set[Path] = set()
    queue = [GENERATOR]
    while queue:
        path = queue.pop()
        if path not in seen:
            seen.add(path)
            queue.extend(_repo_imports(path))
    return seen


def _covered(path: Path, listed: list[str]) -> bool:
    return any(path == Path(entry) or Path(entry) in path.parents for entry in listed)


def test_every_listed_path_exists_and_is_one_plain_token():
    for entry in _runtime_paths():
        assert (ROOT / entry).exists(), entry
        assert re.fullmatch(r"[\w./-]+", entry), entry


def test_the_list_covers_everything_the_generator_imports():
    closure = _generator_closure()
    assert Path("src/inference_config.py") in closure  # the walk finds imports at all
    listed = _runtime_paths()
    assert not sorted(str(p) for p in closure if not _covered(p, listed))


def test_the_list_covers_every_path_a_profile_points_at():
    text = (ROOT / GENERATOR).read_text(encoding="utf-8")
    named = {Path(p) for p in re.findall(r'"((?:src|agents|scripts|docs)/[\w./-]+)"', text)}
    assert Path("src/mcp_handlers/support/codex_app_server_client.py") in named
    assert Path("agents/sdk/src") in named
    listed = _runtime_paths()
    assert not sorted(str(p) for p in named if (ROOT / p).exists() and not _covered(p, listed))
