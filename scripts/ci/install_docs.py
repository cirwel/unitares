"""Compare public install examples with the promoted tag, without importing its code."""

from __future__ import annotations

import argparse
import ast
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

MANUAL = "docs/manual/02-install.md"
BEGIN = "<!-- BEGIN install features -->"
END = "<!-- END install features -->"


@dataclass
class Features:
    commands: set[str]
    switches: dict[str, bool]
    tools: set[str]
    compose_search: str
    compose_backend: str


def _assignment(tree: ast.Module, name: str) -> ast.expr:
    for node in tree.body:
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            if any(isinstance(t, ast.Name) and t.id == name for t in targets) and node.value:
                return node.value
    raise ValueError(f"cannot find {name} in install sources")


def features(read: Callable[[str], str]) -> Features:
    cli = ast.parse(read("src/local_install.py"))
    switches = _assignment(cli, "_SWITCHES")
    if not isinstance(switches, ast.Dict):
        raise ValueError("expected a literal _SWITCHES dictionary")
    defaults = {}
    for key, switch in zip(switches.keys, switches.values):
        if not (
            isinstance(switch, ast.Call)
            and isinstance(switch.func, ast.Name)
            and switch.func.id == "_Switch"
            and switch.args
        ):
            raise ValueError("cannot read local switch defaults")
        defaults[ast.literal_eval(key)] = ast.literal_eval(switch.args[0])
    if not defaults.get("file_claims") or not all(type(v) is bool for v in defaults.values()):
        raise ValueError("check the documented default for local edit leases and settings")

    choices = [
        ast.literal_eval(kw.value)
        for node in ast.walk(cli)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "add_argument"
        and node.args
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == "command"
        for kw in node.keywords
        if kw.arg == "choices"
    ]
    if len(choices) != 1:
        raise ValueError("cannot determine the local CLI commands")
    tools = ast.literal_eval(
        _assignment(ast.parse(read("src/tool_modes.py")), "PROGRESSIVE_MODE_TOOLS")
    )
    compose = read("docker-compose.yml")

    def compose_default(name: str, absent: str | None = None) -> str:
        values = re.findall(rf"^\s*{name}:\s*(.+)$", compose, re.M)
        if not values and absent is not None:
            return absent
        if len(values) == 1:
            match = re.fullmatch(rf"\$\{{{name}:-([\w-]+)\}}", values[0])
            if match:
                return match[1]
        raise ValueError(f"cannot determine the Compose default for {name}")

    return Features(
        set(choices[0]),
        defaults,
        set(tools),
        compose_default("UNITARES_EMBEDDING_RUNTIME", "unset"),
        compose_default("UNITARES_KNOWLEDGE_BACKEND"),
    )


def _cells(info: Features, command: str) -> dict[str, str]:
    search = info.switches.get("search_by_meaning")
    return {
        "Repeat client setup": f"`{command} connect`"
        if "connect" in info.commands
        else "Use manual commands",
        "Local edit leases": "On by default",
        "Advisory `file_claim` in the initial tool list": "Yes"
        if "file_claim" in info.tools
        else "No",
        "Local `settings.toml` keys": ", ".join(f"`{key}`" for key in info.switches),
        "Local search by meaning": "Unavailable"
        if search is None
        else (
            "On by default. Disable with `search_by_meaning = false`"
            if search
            else "Off by default"
        ),
        "Compose embedding runtime": f"`{info.compose_search}`",
        "Compose knowledge backend": f"`{info.compose_backend}`",
    }


def _examples(path: str, text: str, info: Features) -> None:
    # Inspect code examples, not prose like "uvx unitares starts the server".
    fenced = False
    for n, line in enumerate(text.splitlines(), 1):
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        snippets = [line] if fenced else re.findall(r"`([^`]+)`", line)
        for example in snippets:
            for cmd in re.findall(r"\buvx\s+(?:--refresh\s+)?unitares\s+([a-z][\w-]*)", example):
                if cmd not in info.commands:
                    raise ValueError(f"{path}:{n}: unsupported uvx unitares command {cmd!r}")
            setting = re.match(r"\s*([a-z]\w*)\s*=\s*(?:true|false)\b", example)
            if setting and setting[1] != "force_new" and setting[1] not in info.switches:
                raise ValueError(f"{path}:{n}: unsupported local setting {setting[1]!r}")


def render(root: Path) -> str:
    """Validate examples and render the whole manual before promotion writes any files."""
    version = (root / "PUBLISHED_VERSION").read_text().strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+", version):
        raise ValueError(f"invalid PUBLISHED_VERSION {version!r}")

    def tagged(path: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(root), "show", f"refs/tags/v{version}:{path}"],
            capture_output=True,
            text=True,
        )
        if result.returncode:
            raise ValueError(f"cannot read v{version}:{path}. Fetch the release tags and retry.")
        return result.stdout

    if tagged("VERSION").strip() != version:
        raise ValueError(f"tag v{version} declares a different VERSION")
    published = features(tagged)
    source = features(lambda path: (root / path).read_text())
    manual = root / MANUAL
    text = manual.read_text()
    before, _, tail = text.partition(BEGIN)
    previous, _, after = tail.partition(END)
    if text.count(BEGIN) != 1 or text.count(END) != 1 or END not in tail:
        raise ValueError(f"{MANUAL}: expected one marked install features table")

    # Preserve error line numbers below the generated section.
    outside_table = before + "\n" * previous.count("\n") + after
    # The package README is built from its own tree. Public quickstarts must work
    # with the promoted release as well as the next one.
    for path in (
        "README.md",
        MANUAL,
        "docs/install/CHOOSING_INSTALLATION.md",
        "docs/integration/MCP_CLIENTS.md",
        "docs/guides/CONSULT.md",
    ):
        prose = outside_table if path == MANUAL else (root / path).read_text()
        _examples(path, prose, published)
        _examples(path, prose, source)
    _examples("unitares/README.md", (root / "unitares/README.md").read_text(), source)
    released = _cells(published, "uvx unitares")
    current = _cells(source, "uvx --from . unitares")
    table = [
        BEGIN,
        f"| Feature | Release `{version}` | Current source |",
        "|---|---|---|",
    ]
    table.extend(f"| {key} | {value} | {current[key]} |" for key, value in released.items())
    return before + "\n".join([*table, END]) + after


def sync(root: Path, *, write: bool = False) -> None:
    expected = render(root)
    manual = root / MANUAL
    if manual.read_text() != expected:
        if not write:
            raise ValueError(
                f"{MANUAL}: stale install table. Run python3 scripts/ci/install_docs.py --write"
            )
        manual.write_text(expected)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="regenerate the install table")
    try:
        sync(Path(__file__).resolve().parents[2], write=parser.parse_args().write)
    except (ValueError, OSError, SyntaxError) as error:
        sys.exit(f"[install-docs] {error}")
