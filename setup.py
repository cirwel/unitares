"""Puts everything a wheel installs under the one name ``unitares``.

``pyproject.toml`` holds the metadata. An editable install is left alone, so a
checkout, and what plugs into one, imports ``src`` as before.
"""

from pathlib import Path
import shutil

from setuptools import setup
from setuptools.command.bdist_wheel import bdist_wheel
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
        # Keep the per-client bridge independent of the separately released SDK.
        sdk = Path(__file__).parent / "agents" / "sdk" / "src" / "unitares_sdk"
        for module in ("workspace.py", "studies.py", "registry.py", "workspace_agent.py"):
            shutil.copyfile(sdk / module, inside / "src" / "_workspace" / module)


class wheel_under_one_name(bdist_wheel):
    """The metadata names what the wheel installs: only ``unitares``."""

    def egg2dist(self, egginfo_path: str, distinfo_path: str) -> None:
        super().egg2dist(egginfo_path, distinfo_path)
        (Path(distinfo_path) / "top_level.txt").write_text("unitares\n", encoding="utf-8")


setup(cmdclass={"build_py": build_under_one_name, "bdist_wheel": wheel_under_one_name})
