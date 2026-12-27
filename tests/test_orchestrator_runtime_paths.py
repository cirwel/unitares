"""deploy-orchestrator.sh must name what the orchestrator's launch profiles run.

The deploy script skips the restart, and the deployment inventory calls the
service current, when nothing in its RUNTIME_PATHS changed. These tests follow
the generator's imports, the paths it names, and the imports of the standalone
clients it launches. The dialectic reviewer is held to its direct imports: past
those, package imports reach most of src/ (see the script's comment).
"""
from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GENERATOR = Path("scripts/ops/orchestrator-profiles.py")
SUPPORT = Path("src/mcp_handlers/support")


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
        parts = name.split(".")
        # Importing a.b.c also runs a/__init__.py and a/b/__init__.py.
        for depth in range(1, len(parts) + 1):
            stem = Path(*parts[:depth])
            for candidate in (stem.with_suffix(".py"), stem / "__init__.py"):
                if (ROOT / candidate).is_file():
                    found.add(candidate)
    return found


def _import_closure(*start: Path) -> set[Path]:
    seen: set[Path] = set()
    queue = list(start)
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
    closure = _import_closure(GENERATOR)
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


def test_the_list_covers_what_the_standalone_clients_import():
    clients = sorted(p.relative_to(ROOT) for p in (ROOT / SUPPORT).glob("*_client.py"))
    launched = [p for p in clients if str(p) in (ROOT / GENERATOR).read_text(encoding="utf-8")]
    assert len(launched) >= 6
    listed = _runtime_paths()
    # They also load siblings by file name, which an import walk cannot see.
    assert _covered(SUPPORT / "project_access.py", listed)
    closure = _import_closure(*launched)
    assert not sorted(str(p) for p in closure if not _covered(p, listed))


def test_the_list_covers_the_reviewers_own_helpers():
    reviewer = [p.relative_to(ROOT) for p in (ROOT / "agents/dialectic_reviewer").glob("*.py")]
    direct = set().union(*(_repo_imports(p) for p in reviewer))
    assert SUPPORT / "host_adapter.py" in direct
    listed = _runtime_paths()
    helpers = {p for p in direct if p.name != "__init__.py"}
    assert not sorted(str(p) for p in helpers if not _covered(p, listed))
