"""What the published `unitares` package installs. CI builds and runs the real one."""

import ast
from pathlib import Path
import sys
import tomllib

from unitares import cli

REPO = Path(__file__).resolve().parent.parent
PROJECT = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))


def test_every_server_tree_moves_under_the_one_public_name():
    """A tree added to the package but not to setup.py would land beside other people's."""
    setup = ast.parse((REPO / "setup.py").read_text(encoding="utf-8"))
    moved = next(
        ast.literal_eval(node.value) for node in setup.body
        if isinstance(node, ast.Assign) and node.targets[0].id == "SERVER_TREES"
    )
    packaged = {name.split(".")[0] for name in PROJECT["tool"]["setuptools"]["packages"]["find"]["include"]}
    assert set(moved) == packaged - {"unitares"}


def test_the_version_is_read_under_the_name_it_is_published_as():
    assert f'distribution_version("{PROJECT["project"]["name"]}")' in (REPO / "src/versioning.py").read_text(encoding="utf-8")


def test_the_commands_find_the_server_in_a_checkout_and_in_a_package(monkeypatch, tmp_path):
    assert cli.server_root() == REPO
    (tmp_path / "unitares" / "_server").mkdir(parents=True)
    monkeypatch.setattr(cli, "__file__", str(tmp_path / "unitares" / "cli.py"))
    assert cli.server_root() == (tmp_path / "unitares" / "_server").resolve()


def test_the_commands_run_the_server(monkeypatch):
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.setattr("src.local_install.cli_main", lambda: 3)
    monkeypatch.setattr("src.trial_mcp.cli_main", lambda: 4)
    assert (cli.main(), cli.trial()) == (3, 4)
