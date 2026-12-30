"""Test-only agent state directory isolation for in-process and subprocess servers."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Callable


def install_agent_state_isolation(
    agent_state_root: Path,
    *,
    repo_root: Path | None = None,
    setattr_fn: Callable[[object, str, object], None] = setattr,
) -> Path:
    """Redirect both agent_monitor_state and UNITARESMonitor persisted state.

    Keeps both writers (``get_state_file`` / ``save_monitor_state``) and
    ``UNITARESMonitor.{load,save}_persisted_state`` pointing at
    ``agent_state_root / "data" / "agents"`` when a test has not explicitly
    overridden ``project_root`` / ``src._imports._project_root``, so in-process
    workers and subprocess test servers share one consistent isolated directory
    without mutating ``<checkout>/data/agents`` or adding a partial env flag.
    """
    root = Path(agent_state_root)
    (root / "data" / "agents").mkdir(parents=True, exist_ok=True)
    real_repo_root = (
        Path(repo_root).resolve()
        if repo_root is not None
        else Path(__file__).resolve().parents[2]
    )

    import src._imports as _imports
    import src.agent_monitor_state as agent_monitor_state
    import src.governance_monitor as governance_monitor_mod

    setattr_fn(agent_monitor_state, "project_root", root)

    def _wrap_persisted_state(orig_fn):
        root_str = str(root)

        def _wrapped(self, *args, **kwargs):
            prev = getattr(_imports, "_project_root", None)
            if prev is None or Path(prev).resolve() == real_repo_root:
                had_root = root_str in sys.path
                _imports._project_root = root
                try:
                    return orig_fn(self, *args, **kwargs)
                finally:
                    _imports._project_root = prev
                    if not had_root:
                        sys.path[:] = [p for p in sys.path if p != root_str]
            return orig_fn(self, *args, **kwargs)

        return _wrapped

    setattr_fn(
        governance_monitor_mod.UNITARESMonitor,
        "load_persisted_state",
        _wrap_persisted_state(governance_monitor_mod.UNITARESMonitor.load_persisted_state),
    )
    setattr_fn(
        governance_monitor_mod.UNITARESMonitor,
        "save_persisted_state",
        _wrap_persisted_state(governance_monitor_mod.UNITARESMonitor.save_persisted_state),
    )
    return root
