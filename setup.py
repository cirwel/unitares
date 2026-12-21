"""Puts everything a wheel installs under the one name ``unitares``.

``pyproject.toml`` holds the metadata. An editable install is left alone, so a
checkout, and what plugs into one, imports ``src`` as before.
"""

from pathlib import Path
import shutil

from setuptools import setup
from setuptools.command.build_py import build_py

SERVER_TREES = ("src", "config", "governance_core", "db", "dashboard", "skills")


class build_under_one_name(build_py):
    def run(self) -> None:
        super().run()
        if self.editable_mode:
            return
        built = Path(self.build_lib)
        inside = built / "unitares" / "_server"
        shutil.rmtree(inside, ignore_errors=True)  # Left by an earlier build in this folder.
        inside.mkdir(parents=True)
        for name in SERVER_TREES:
            (built / name).rename(inside / name)


setup(cmdclass={"build_py": build_under_one_name})
