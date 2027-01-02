#!/usr/bin/env python3
"""Classify a queue observation's author family from its Model signature.

The merge queue records `author_family` for fleet consumers. Review credit
stays with `review_gate.py`; this helper only names the family that wrote
the PR. It uses the gate's author classifier so a concrete Grok, GLM,
DeepSeek or Muse signature is not left unclassified. Branch prefixes are
ignored: `grok/` names no family, because T3's cursor driver can serve
models from more than one family.
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
import sys

GATE = Path(__file__).resolve().parents[1] / "dev" / "review_gate.py"
LABEL_FAMILY = {
    "agent/claude": "anthropic",
    "agent/gpt": "openai",
    "agent/gemini": "google",
    "agent/grok": "xai",
    "agent/glm": "zhipu",
    "agent/deepseek": "deepseek",
    "agent/muse": "meta",
}


def _gate():
    spec = importlib.util.spec_from_file_location("review_gate_author_family", GATE)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {GATE}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def author_family(model: str, labels: list[str] | None = None) -> str:
    family = _gate()._author_model_family(model or "")
    if family:
        return family
    for label in labels or []:
        mapped = LABEL_FAMILY.get(label)
        if mapped:
            return mapped
    return "unclassified"


def main(argv: list[str]) -> int:
    model = argv[1] if len(argv) > 1 else ""
    labels = argv[2:]
    print(author_family(model, labels))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
