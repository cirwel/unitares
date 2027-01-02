"""Queue author-family helper uses the review gate's Model classifier."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
HELPER = REPO / "scripts/ops/queue_author_family.py"


def _helper():
    spec = importlib.util.spec_from_file_location("queue_author_family", HELPER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "model,labels,family",
    [
        ("grok-4.7", [], "xai"),
        ("x-ai/grok-4.7", [], "xai"),
        ("cursor:grok-4.7", [], "xai"),
        ("glm-5.3", [], "zhipu"),
        ("deepseek-v3", [], "deepseek"),
        ("muse-spark-1.3", [], "meta"),
        ("claude-opus-5-5", [], "anthropic"),
        ("o3", [], "openai"),
        ("o3-mini", [], "openai"),
        ("o4-mini", [], "openai"),
        ("unavailable", ["agent/grok"], "xai"),
        ("unavailable", ["not agent/claude"], "unclassified"),
        ("", [], "unclassified"),
        ("unavailable", [], "unclassified"),
    ],
)
def test_author_family_follows_model_then_label(model, labels, family):
    assert _helper().author_family(model, labels) == family


def test_gate_failure_does_not_classify_from_labels(monkeypatch):
    helper = _helper()

    def boom():
        raise RuntimeError("gate missing")

    monkeypatch.setattr(helper, "_gate", boom)
    with pytest.raises(RuntimeError, match="gate missing"):
        helper.author_family("grok-4.7", ["agent/claude"])
    with pytest.raises(RuntimeError, match="gate missing"):
        helper.author_family("unavailable", ["agent/grok"])
    assert helper.author_family("", ["agent/grok"]) == "xai"


def test_cli_exits_nonzero_when_gate_cannot_load(tmp_path):
    missing = tmp_path / "missing-review-gate.py"
    broken = tmp_path / "queue_author_family.py"
    broken.write_text(
        HELPER.read_text().replace(
            'GATE = Path(__file__).resolve().parents[1] / "dev" / "review_gate.py"',
            f"GATE = Path({str(missing)!r})",
        )
    )
    result = subprocess.run(
        [sys.executable, str(broken), "claude-opus-5-5", "--labels-json", '["agent/gpt"]'],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert result.stdout.strip() == ""
