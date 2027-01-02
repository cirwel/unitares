"""call_model was deprecated 2026-10-16 and pruned after its window.

It was deprecated in favour of consult(effort='standard'): a second public
name for a lane consult already owns. The gateway intent classifier and the
KG stale-entry check call the handler function, not the public name, so the
public registration was removed (register=False, no ToolMeta record, no
deprecation-registry entry) while the handler stays importable. Its HF model
selection, temperature and max_tokens controls retired with it.
"""

import sys
from pathlib import Path

project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

import src.mcp_handlers  # noqa: F401  registers every @mcp_tool handler
from src.mcp_handlers.decorators import (
    get_tool_metadata,
    get_tool_registry,
    is_tool_deprecated,
)
from src.mcp_handlers.introspection.tool_catalog import (
    DEPRECATION_REGISTRY,
    describe_tool_deprecation_block,
)
from src.tool_descriptions import TOOL_DESCRIPTIONS, TOOL_SUMMARIES


def test_call_model_public_name_is_pruned():
    assert "call_model" not in get_tool_registry()
    assert "call_model" not in TOOL_DESCRIPTIONS
    assert "call_model" not in DEPRECATION_REGISTRY
    assert describe_tool_deprecation_block("call_model") is None


def test_call_model_handler_stays_importable_for_internal_callers():
    from src.mcp_handlers.support.model_inference import handle_call_model

    assert callable(handle_call_model)


def test_consult_is_not_deprecated():
    from src.mcp_handlers.decorators import is_tool_deprecated

    assert not is_tool_deprecated("consult")
    assert describe_tool_deprecation_block("consult") is None


def test_no_description_recommends_call_model():
    assert "for a raw completion use call_model" not in TOOL_DESCRIPTIONS["delegate_inference"]
    assert "Use call_model or delegate_inference" not in TOOL_DESCRIPTIONS["consult"]
    assert "call_model or delegate_inference" not in TOOL_DESCRIPTIONS["describe_inference_host"]


def test_consult_local_examples_are_opt_in_and_only_documentation(monkeypatch):
    from src.tool_schemas import advertised_input_schema

    schema = {"properties": {"model": {"description": "Full", "brief": "Short"}}}

    def model(mode):
        return advertised_input_schema("consult", schema, field_descriptions=mode)["properties"]["model"]

    monkeypatch.delenv("UNITARES_CONSULT_MODEL_HINTS", raising=False)
    assert model("brief") == {"description": "Short"}
    monkeypatch.setenv("UNITARES_CONSULT_MODEL_HINTS",
                       "bad/path, a:1, a:1, bad name, b-2, c.3, fourth")
    assert model("brief") == {"description": "Short Local examples: a:1, b-2, c.3."}
    assert model("full") == {"description": "Full Local examples: a:1, b-2, c.3."}
    assert model("off") == {}
    assert "local model" in TOOL_SUMMARIES["consult"]


def test_delegate_inference_is_deprecated_in_favour_of_consult():
    assert "delegate_inference" in get_tool_registry()
    assert is_tool_deprecated("delegate_inference")
    assert get_tool_metadata("delegate_inference")["superseded_by"] == "consult"
    block = describe_tool_deprecation_block("delegate_inference")
    assert block is not None
    assert block["superseded_by"] == "consult"
    assert "consult(" in block["migration"]
    assert "deprecated" in TOOL_SUMMARIES["delegate_inference"].lower()
    assert "consult(" in TOOL_SUMMARIES["delegate_inference"]
    assert "Use delegate_inference for model" not in TOOL_DESCRIPTIONS["consult"]
