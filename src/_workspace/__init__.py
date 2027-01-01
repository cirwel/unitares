"""Private SDK subset. Wheels carry the workspace modules here. Source trees use the originals."""

from pathlib import Path

_here = Path(__file__).resolve().parent
if not (_here / "workspace_agent.py").is_file():
    __path__ = [str(_here.parents[1] / "agents" / "sdk" / "src" / "unitares_sdk")]
