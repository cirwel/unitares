"""Queue author-family helper uses the review gate's Model classifier."""

from __future__ import annotations

import importlib.util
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
