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
import json
from pathlib import Path
import re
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
# The previous queue classifier treated these as OpenAI. The gate tokenizer
# drops digits, so o3-mini is otherwise unclassified.
_O_SERIES = re.compile(r"^o[134](?:-|$)", re.IGNORECASE)


def _gate():
    spec = importlib.util.spec_from_file_location("review_gate_author_family", GATE)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {GATE}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _model_family(model: str) -> str | None:
    text = (model or "").strip()
    if not text:
        return None
    # Let gate load/classify failures propagate. The babysitter treats a
    # non-zero helper exit as "helper failed" and runs the previous jq rule.
    family = _gate()._author_model_family(text)
    if family:
        return family
    if _O_SERIES.match(text):
        return "openai"
    return None


def author_family(model: str, labels: list[str] | None = None) -> str:
    family = _model_family(model)
    if family:
        return family
    for label in labels or []:
        mapped = LABEL_FAMILY.get(label)
        if mapped:
            return mapped
    return "unclassified"


def main(argv: list[str]) -> int:
    model = argv[1] if len(argv) > 1 else ""
    labels: list[str] = []
    rest = argv[2:]
    if rest[:1] == ["--labels-json"]:
        raw = rest[1] if len(rest) > 1 else "[]"
        parsed = json.loads(raw)
        if not isinstance(parsed, list) or not all(isinstance(item, str) for item in parsed):
            raise SystemExit("labels-json must be a JSON array of strings")
        labels = parsed
    else:
        labels = rest
    print(author_family(model, labels))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
