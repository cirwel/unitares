"""Primary-workflow parameter normalization for friendly aliases.

Raw implementation tools stay strict: process_agent_update rejects complexity
outside 0-1. The sync_state workflow alias absorbs common agent
vocabulary by normalizing it BEFORE schema validation, and the dispatch
envelope discloses every transform via ``normalized_parameters``.

The friendly memory-search alias also materializes its advertised compact
default before canonical validation and suppresses inline detail serialization
unless the caller deliberately selects full mode. Canonical ``knowledge``
semantics remain unchanged.

Bare numerics above 1 are never silently rescaled — a bare 5 could mean 5/10
or 5/100, so the caller must declare the scale (``{"value": 5, "scale": 10}``)
or use a named level.
"""

from typing import Any, Callable, Dict

# Named levels accepted on workflow tools. Synonyms map to the same anchor
# values so the disclosure record stays unambiguous.
NAMED_LEVELS: Dict[str, float] = {
    "trivial": 0.1,
    "minimal": 0.1,
    "low": 0.3,
    "simple": 0.3,
    "medium": 0.5,
    "moderate": 0.5,
    "high": 0.7,
    "complex": 0.7,
    "very_high": 0.9,
    "critical": 0.9,
}

_LEVELS_DISPLAY = "'trivial'|'low'|'medium'|'high'|'very_high'"

# Normalizer return type: {param: {"from": ..., "to": ..., "interpretation": ...}}
NormalizationRecords = Dict[str, Dict[str, Any]]
ParamNormalizer = Callable[[Dict[str, Any]], NormalizationRecords]

# Internal alias-to-envelope handoff. These keys deliberately survive schema
# validation so the post-execution experience envelope can distinguish an
# upstream digest from a full payload that was serialized and then discarded.
FRIENDLY_SEARCH_DETAIL_POLICY_KEY = "_friendly_search_detail_policy"
FRIENDLY_SEARCH_DETAILS_REQUESTED_KEY = "_friendly_search_details_requested"
# The reply shape a friendly alias uses when nothing else chose one
# (ToolAlias.default_response_mode); ranked below response_mode, the agent's
# verbosity preference and the server-wide override.
ALIAS_RESPONSE_MODE_KEY = "_alias_response_mode"
# Marks calls dispatched through the sync_state alias (whose receipt envelope
# omits E/I/S/V and axis_readings, unlike canonical process_agent_update).
SYNC_STATE_ALIAS_KEY = "_sync_state_alias"


def caller_response_mode(arguments: Any) -> Any:
    """The response_mode the caller chose, or None when it chose none.

    Validation fills an omitted response_mode with the schema default 'auto',
    so 'auto' alone cannot say whether the caller asked for it. The alias
    layer sets ALIAS_RESPONSE_MODE_KEY only when response_mode was omitted,
    so with that key present an 'auto' is the schema default, not a choice.
    """
    if not isinstance(arguments, dict):
        return None
    requested = arguments.get("response_mode")
    if arguments.get(ALIAS_RESPONSE_MODE_KEY) and str(requested or "auto").strip().lower() == "auto":
        return None
    return requested


class ParamNormalizationError(ValueError):
    """A workflow parameter could not be normalized unambiguously."""

    def __init__(self, message: str, *, parameter: str, provided: Any):
        super().__init__(message)
        self.parameter = parameter
        self.provided = provided


def _accepted_forms(param: str, *, scale_object: bool = True) -> str:
    if not scale_object:
        return (
            f"a 0-1 float ({param}=0.7) or a named level ({_LEVELS_DISPLAY}); "
            f"for any other scale, divide by the scale you meant first "
            f"(e.g. 5 out of 10 -> {param}=0.5)"
        )
    return (
        f"a 0-1 float ({param}=0.7), a named level ({_LEVELS_DISPLAY}), or an "
        f"explicit scale object ({param}={{'value': 5, 'scale': 10}})"
    )


def _real_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def normalize_unit_interval(
    param: str, *, advertise_scale_object: bool = True
) -> ParamNormalizer:
    """Build an alias-layer normalizer for a 0-1 parameter.

    The returned callable mutates the arguments dict in place and returns
    disclosure records for the response envelope (empty dict when the value
    passed through untouched).

    ``advertise_scale_object=False`` keeps error text from recommending the
    ``{'value', 'scale'}`` form for tools whose advertised schema rejects
    objects; the object is still normalized if it reaches the normalizer.
    """

    def _reject(provided: Any, message: str) -> None:
        raise ParamNormalizationError(message, parameter=param, provided=provided)

    def _reject_ambiguous(provided: Any) -> None:
        _reject(
            provided,
            f"{param}={provided!r} is ambiguous: bare numeric values must "
            f"already be on the 0-1 scale (a bare 5 could mean 5/10 or "
            f"5/100). Use {_accepted_forms(param, scale_object=advertise_scale_object)}.",
        )

    def _normalize_scale_object(value: Dict[str, Any]) -> float:
        unexpected = set(value) - {"value", "scale"}
        if unexpected or "value" not in value or "scale" not in value:
            _reject(
                value,
                f"{param} object must have exactly the keys 'value' and "
                f"'scale', e.g. {param}={{'value': 5, 'scale': 10}}. "
                f"Got keys: {sorted(value)}.",
            )
        raw_value, raw_scale = value["value"], value["scale"]
        if not _real_number(raw_value) or not _real_number(raw_scale):
            _reject(value, f"{param}: 'value' and 'scale' must both be numbers.")
        if raw_scale < 1:
            _reject(value, f"{param}: 'scale' must be >= 1, got {raw_scale}.")
        if not 0 <= raw_value <= raw_scale:
            _reject(
                value,
                f"{param}: 'value' must be between 0 and 'scale' "
                f"({raw_scale}), got {raw_value}.",
            )
        return round(raw_value / raw_scale, 4)

    def _normalize(arguments: Dict[str, Any]) -> NormalizationRecords:
        if param not in arguments:
            return {}
        value = arguments[param]
        if value is None:
            return {}

        if _real_number(value):
            if 0.0 <= float(value) <= 1.0:
                return {}
            _reject_ambiguous(value)

        if isinstance(value, str):
            level = value.strip().lower().replace("-", "_").replace(" ", "_")
            if level in NAMED_LEVELS:
                normalized = NAMED_LEVELS[level]
                arguments[param] = normalized
                return {
                    param: {
                        "from": value,
                        "to": normalized,
                        "interpretation": "named_level",
                    }
                }
            try:
                numeric = float(value)
            except ValueError:
                _reject(
                    value,
                    f"{param}={value!r} is not a named level. Use "
                    f"{_accepted_forms(param, scale_object=advertise_scale_object)}.",
                )
            if 0.0 <= numeric <= 1.0:
                # In-range numeric strings are valid canonical input; the
                # schema's own coercion owns them.
                return {}
            _reject_ambiguous(value)

        if isinstance(value, dict):
            normalized = _normalize_scale_object(value)
            arguments[param] = normalized
            return {
                param: {
                    "from": {"value": value["value"], "scale": value["scale"]},
                    "to": normalized,
                    "interpretation": "explicit_scale",
                }
            }

        _reject(
            value,
            f"{param} got unsupported type {type(value).__name__}. Use "
            f"{_accepted_forms(param, scale_object=advertise_scale_object)}.",
        )

    return _normalize


def normalize_compact_search_details(arguments: Dict[str, Any]) -> NormalizationRecords:
    """Keep the friendly compact search path digest-sized before serialization.

    ``knowledge`` retains its canonical detail semantics. Only the
    ``search_shared_memory`` alias uses this normalizer: compact/lean responses
    force ``include_details=False`` before the handler builds its result, while
    full mode remains an explicit escape hatch for inline details.
    """
    response_mode = str(arguments.get("response_mode") or "lean").strip().lower()
    # The alias advertises lean as its default, but canonical validation
    # otherwise fills KnowledgeParams.response_mode="full" after alias
    # resolution. Materialize the friendly default now so execution matches
    # the schema agents actually saw.
    if not arguments.get("response_mode"):
        arguments["response_mode"] = "lean"
    if isinstance(arguments.get("discovery_id"), str) and arguments["discovery_id"].strip():
        # Single-finding detail lookup returns details directly; do not force
        # include_details=False or report a misleading normalization.
        return {}
    if response_mode == "full":
        return {}

    provided = arguments.get("include_details")
    requested = provided is True or (
        isinstance(provided, str)
        and provided.strip().lower() in {"true", "1", "yes", "on"}
    )
    arguments[FRIENDLY_SEARCH_DETAIL_POLICY_KEY] = "digest_before_serialization"
    arguments[FRIENDLY_SEARCH_DETAILS_REQUESTED_KEY] = requested
    arguments["include_details"] = False

    if not requested:
        return {}
    return {
        "include_details": {
            "from": provided,
            "to": False,
            "interpretation": "compact_digest_before_serialization",
        }
    }


METRICS_VERBOSITY_TIERS = ("minimal", "standard", "full")
#: The strings GetGovernanceMetricsParams coerces to lite=True; every other
#: string becomes False. Shared so a resolver fed raw arguments and one fed
#: validated arguments land on the same tier.
LITE_TRUE_STRINGS = ("true", "1", "yes")


def resolve_metrics_verbosity(arguments: Dict[str, Any] | None) -> str:
    """The get_governance_metrics tier a call is served, from its arguments.

    One resolver for the handler that builds the payload and the envelope that
    describes it. They used to decide separately and disagreed on an explicit
    ``lite: null``: the handler read None as falsy and built ``full`` while the
    envelope read it as the default and reported ``minimal`` (review of #2430).
    A valid ``verbosity`` wins; otherwise ``lite`` decides. None or absent means
    the default (minimal); a string follows the schema's coercion exactly.
    """
    arguments = arguments or {}
    # Exact match, as the handler always did: no case folding or stripping. Only
    # the unvalidated route (REST get_governance_metrics) ever hands this an
    # off-list value, which falls through to lite as before; validated routes
    # (/mcp/, REST check_working_state) refuse it at the schema's Literal.
    verbosity = arguments.get("verbosity")
    if isinstance(verbosity, str) and verbosity in METRICS_VERBOSITY_TIERS:
        return verbosity
    lite = arguments.get("lite")
    if lite is None:
        return "minimal"
    if isinstance(lite, str):
        return "minimal" if lite.lower() in LITE_TRUE_STRINGS else "full"
    return "minimal" if lite else "full"
