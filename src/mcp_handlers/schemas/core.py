import json
import math
from collections.abc import Mapping, Sequence
from datetime import datetime
from numbers import Integral, Real
from typing import Annotated, Optional, Union, Literal, Dict, Any, List
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    WithJsonSchema,
    field_validator,
    model_validator,
)
from pydantic_core import InitErrorDetails, PydanticCustomError
from .mixins import AgentIdentityMixin

# Deterministic storage-hygiene ceilings on non-EISV metadata bags and
# deprecated parameter vectors. Enforced in Pydantic validators (never in Field
# schema kwargs) so advertised input_schema_sha256 digests stay unchanged and
# frozen SH1 EISV formulas (complexity, confidence) are untouched.
METADATA_BAG_MAX_DEPTH = 8
METADATA_BAG_MAX_KEYS = 256
METADATA_BAG_MAX_NODES = 2048
METADATA_BAG_MAX_BYTES = 131_072
METADATA_KEY_MAX_CHARS = 512
METADATA_INT_MAX_BITS = 1024
PARAMETERS_MAX_ITEMS = 256
EXTRA_PASSTHROUGH_MAX_KEYS = 64
EXTRA_STRING_MAX_BYTES = 32_768
# Exact internal marker set written by recover_mangled_s22_provenance before
# model_validate; middleware handoff keys in params_step._VALIDATION_CONTEXT_KEYS
# are stripped before model_validate and restored after it, so prefix wildcards
# must never be exempted here.
_TRUSTED_INTERNAL_EXTRA_KEYS = frozenset({
    "_recovered_mangled_provenance",
})


def _raise_bounds_error(
    cls_name: str,
    field_name: str,
    reason: str,
    *,
    reason_code: str = "other_bounds",
) -> None:
    """Raise a located ValidationError without echoing untrusted payload bytes."""
    raise ValidationError.from_exception_data(
        cls_name,
        [
            InitErrorDetails(
                type=PydanticCustomError(
                    "metadata_bounds_exceeded",
                    "{field_name} exceeds metadata bounds ({reason})",
                    {
                        "field_name": field_name,
                        "reason": reason,
                        "reason_code": reason_code,
                    },
                ),
                loc=(field_name,),
                input=None,
            )
        ],
    )


def _validate_bounded_text(
    value: Optional[str],
    *,
    cls_name: str,
    field_name: str,
    max_bytes: int = EXTRA_STRING_MAX_BYTES,
    forbid_nul: bool = False,
) -> None:
    if value is None:
        return
    if forbid_nul and "\x00" in value:
        _raise_bounds_error(
            cls_name,
            field_name,
            "contains NUL byte",
            reason_code="nul_byte",
        )
    if len(value) > max_bytes:
        _raise_bounds_error(
            cls_name,
            field_name,
            f"character length {len(value)} exceeds max {max_bytes}",
            reason_code="text_max_bytes",
        )
    try:
        encoded_len = len(value.encode("utf-8"))
    except UnicodeEncodeError:
        _raise_bounds_error(
            cls_name,
            field_name,
            "contains lone surrogate",
            reason_code="surrogate",
        )
    if encoded_len > max_bytes:
        _raise_bounds_error(
            cls_name,
            field_name,
            f"UTF-8 byte length {encoded_len} exceeds max {max_bytes}",
            reason_code="text_max_bytes",
        )


def _validate_finite_float_list(
    values: Optional[List[float]],
    *,
    cls_name: str,
    field_name: str,
    max_items: int,
) -> None:
    if values is None:
        return
    if len(values) > max_items:
        _raise_bounds_error(
            cls_name,
            field_name,
            f"length {len(values)} exceeds max {max_items}",
            reason_code="list_max_items",
        )
    for item in values:
        if isinstance(item, bool) or not isinstance(item, Real) or not math.isfinite(float(item)):
            _raise_bounds_error(
                cls_name,
                field_name,
                "contains non-finite or non-numeric float",
                reason_code="non_finite_float",
            )


def _is_container(obj: Any) -> bool:
    return isinstance(obj, Mapping) or (
        isinstance(obj, Sequence) and not isinstance(obj, (str, bytes, bytearray))
    )


def _validate_scalar_leaf(
    v: Any,
    *,
    cls_name: str,
    field_name: str,
    allow_non_finite_floats: bool,
) -> Any:
    if v is None or isinstance(v, bool):
        return v
    if isinstance(v, str):
        if len(v) > METADATA_BAG_MAX_BYTES:
            _raise_bounds_error(
                cls_name,
                field_name,
                f"string length {len(v)} exceeds max {METADATA_BAG_MAX_BYTES}",
                reason_code="max_bytes",
            )
        return v
    if isinstance(v, Integral):
        iv = int(v)
        if abs(iv).bit_length() > METADATA_INT_MAX_BITS:
            _raise_bounds_error(
                cls_name,
                field_name,
                "integer magnitude exceeds safe bound",
                reason_code="int_max_bits",
            )
        return iv
    if isinstance(v, Real):
        fv = float(v)
        if not allow_non_finite_floats and not math.isfinite(fv):
            _raise_bounds_error(
                cls_name,
                field_name,
                "contains non-finite float",
                reason_code="non_finite_float",
            )
        return fv
    _raise_bounds_error(
        cls_name,
        field_name,
        f"unsupported value type {type(v).__name__}",
        reason_code="unsupported_type",
    )


def _validate_metadata_bag(
    value: Any,
    *,
    cls_name: str,
    field_name: str,
    allow_non_finite_floats: bool = False,
) -> None:
    """Iterative structural + byte bound check on non-EISV metadata containers."""
    if value is None:
        return
    if not _is_container(value):
        _raise_bounds_error(
            cls_name,
            field_name,
            "must be a JSON object or array",
            reason_code="invalid_container",
        )

    nodes = 1
    char_budget = 0
    stack: list[tuple[Any, int]] = [(value, 1)]
    while stack:
        current, depth = stack.pop()
        if depth > METADATA_BAG_MAX_DEPTH:
            _raise_bounds_error(
                cls_name,
                field_name,
                f"nesting depth exceeds max {METADATA_BAG_MAX_DEPTH}",
                reason_code="max_depth",
            )
        if isinstance(current, Mapping):
            key_count = len(current)
            if key_count > METADATA_BAG_MAX_KEYS:
                _raise_bounds_error(
                    cls_name,
                    field_name,
                    f"mapping key count {key_count} exceeds max {METADATA_BAG_MAX_KEYS}",
                    reason_code="max_keys",
                )
            nodes += key_count
            if nodes > METADATA_BAG_MAX_NODES:
                _raise_bounds_error(
                    cls_name,
                    field_name,
                    f"total items exceed max {METADATA_BAG_MAX_NODES}",
                    reason_code="max_nodes",
                )
            for k, v in current.items():
                if not isinstance(k, str) or len(k) > METADATA_KEY_MAX_CHARS:
                    _raise_bounds_error(
                        cls_name,
                        field_name,
                        f"mapping keys must be strings of at most {METADATA_KEY_MAX_CHARS} chars",
                        reason_code="key_max_chars",
                    )
                char_budget += len(k)
                if char_budget > METADATA_BAG_MAX_BYTES:
                    _raise_bounds_error(
                        cls_name,
                        field_name,
                        f"serialized size exceeds max {METADATA_BAG_MAX_BYTES}",
                        reason_code="max_bytes",
                    )
                if _is_container(v):
                    stack.append((v, depth + 1))
                else:
                    _validate_scalar_leaf(
                        v,
                        cls_name=cls_name,
                        field_name=field_name,
                        allow_non_finite_floats=allow_non_finite_floats,
                    )
                    if isinstance(v, str):
                        char_budget += len(v)
                        if char_budget > METADATA_BAG_MAX_BYTES:
                            _raise_bounds_error(
                                cls_name,
                                field_name,
                                f"serialized size exceeds max {METADATA_BAG_MAX_BYTES}",
                                reason_code="max_bytes",
                            )
        else:
            item_count = len(current)
            nodes += item_count
            if nodes > METADATA_BAG_MAX_NODES:
                _raise_bounds_error(
                    cls_name,
                    field_name,
                    f"total items exceed max {METADATA_BAG_MAX_NODES}",
                    reason_code="max_nodes",
                )
            for v in current:
                if _is_container(v):
                    stack.append((v, depth + 1))
                else:
                    _validate_scalar_leaf(
                        v,
                        cls_name=cls_name,
                        field_name=field_name,
                        allow_non_finite_floats=allow_non_finite_floats,
                    )
                    if isinstance(v, str):
                        char_budget += len(v)
                        if char_budget > METADATA_BAG_MAX_BYTES:
                            _raise_bounds_error(
                                cls_name,
                                field_name,
                                f"serialized size exceeds max {METADATA_BAG_MAX_BYTES}",
                                reason_code="max_bytes",
                            )

    try:
        encoded = json.dumps(
            value,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=allow_non_finite_floats,
            default=lambda o: int(o) if isinstance(o, Integral) else float(o) if isinstance(o, Real) else (_ for _ in ()).throw(TypeError()),
        ).encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError):
        _raise_bounds_error(
            cls_name,
            field_name,
            "contains non-JSON-encodable value or surrogate",
            reason_code="surrogate",
        )

    if len(encoded) > METADATA_BAG_MAX_BYTES:
        _raise_bounds_error(
            cls_name,
            field_name,
            f"serialized size {len(encoded)} bytes exceeds max {METADATA_BAG_MAX_BYTES}",
            reason_code="max_bytes",
        )


# Single source of truth for the task_type Literal — used by
# ProcessAgentUpdateParams and BootstrapStateParams. If the canonical set
# changes, edit it here.
TaskType = Literal[
    "convergent", "divergent", "mixed", "refactoring", "bugfix", "testing",
    "documentation", "feature", "exploration", "research", "design", "debugging",
    "review", "deployment", "introspection"
]

ToolResultKind = Literal["command", "test", "lint", "build", "file_op", "tool_call"]

StateEpistemicClass = Literal[
    "agent_report",
    "substrate_observation",
    "substrate_interpretation",
    "prediction",
    "synthetic",
]
ProcessUpdateEpistemicClass = Literal[
    "agent_report",
    "substrate_observation",
    "substrate_interpretation",
    "prediction",
]


_COMPLEXITY_ALIAS_HINT = (
    " For 1-10 or other scales, call sync_state with a 0-1 number "
    "(e.g. 5/10 = 0.5) or a named level like 'medium'."
)


# How a 0-1 check-in value is ADVERTISED. It changes nothing about validation.
#
# The fields are `Union[float, str, None] = Field(ge=0.0, le=1.0)`, and left to
# itself Pydantic advertises two falsehoods for that. It emits the bound as
# `ge`/`le` beside an inner anyOf, and those are not JSON Schema keywords, so
# 99.0 and -5.0 were advertised as legal and then refused. The `str` member
# emits a bare `string` branch, so "x" and "medium" were advertised as legal too.
#
# `WithJsonSchema` replaces only the emitted schema: the bound as
# `minimum`/`maximum`, and a string branch whose regex matches only numeric
# strings inside [0, 1]. The type and the `Field(ge=..., le=...)` bound stay
# exactly as they were, and that is deliberate, because where the bound sits
# decides the error a caller receives. Moving it onto each Union member emits
# this same schema, but then 2 is refused with two errors, at
# `complexity.constrained-float` and `complexity.constrained-str`, instead of
# one at `complexity`. tests/test_mcp_schema_parity.py pins the error lists.
#
# The string branch stays, rather than being dropped, because the MCP transport
# builds its argument model from the advertised schema. Without one it refuses
# "x" and "medium" itself with a generic parse error, before the before-validator
# below can name the accepted forms and point at the check-in aliases.
#
# A few numeric strings are accepted without being advertised (" 0.5", "+0.5",
# "5e-1"), which is the safe direction. The regex is never evaluated: the
# before-validator turns every string into a float first.
#
# sync_state's `complexity` also advertises the named levels its normalizer
# accepts, through an alias schema override in src/alias_schema.py, which must
# repeat this regex; tests/test_mcp_schema_parity.py pins the two equal.
UNIT_INTERVAL_STRING_PATTERN = r"^(0(\.\d+)?|1(\.0+)?|\.\d+)$"
_ADVERTISED_UNIT_INTERVAL = WithJsonSchema(
    {
        "anyOf": [
            {"type": "number", "minimum": 0.0, "maximum": 1.0},
            {"type": "string", "pattern": UNIT_INTERVAL_STRING_PATTERN},
            {"type": "null"},
        ]
    }
)


def _coerce_unit_string_fields(data: Any, *field_names: str, alias_hint: str = "") -> Any:
    """Coerce numeric strings to float BEFORE field validation.

    ge/le on Union[float, str, None] raises a bare TypeError when the value
    is a string, which the dispatch middleware's generic except treats as
    "validation unavailable" — so '5' and 'abc' used to reach handlers
    unvalidated. Coercing here lets the field's own ge/le enforce the 0-1
    range; unparseable strings reject instead of silently degrading.
    Canonical check-in tools are strict; the sync_state alias normalizes
    richer vocabulary upstream."""
    if not isinstance(data, dict):
        return data
    coerced = None
    for field_name in field_names:
        value = data.get(field_name)
        if isinstance(value, str):
            try:
                numeric = float(value)
            except ValueError:
                hint = alias_hint if field_name == "complexity" else ""
                raise ValueError(
                    f"{field_name} must be a number between 0 and 1, got "
                    f"{value!r}.{hint}"
                )
            if coerced is None:
                coerced = dict(data)
            coerced[field_name] = numeric
    return coerced if coerced is not None else data


def _infer_tool_result_kind(tool: Any, summary: Any = "") -> str:
    text = f"{tool or ''} {summary or ''}".strip().lower()
    tool_text = str(tool or "").lower()

    test_markers = (
        "pytest", "unittest", "jest", "vitest", "go test", "cargo test",
        "npm test", "test-cache", "tests",
    )
    lint_markers = ("ruff", "flake8", "eslint", "mypy", "pylint", "lint")
    build_markers = ("build", "make", "cargo build", "npm run build")
    file_markers = ("apply_patch", "patch", "write_file", "edit_file")

    if any(marker in text for marker in test_markers) or tool_text == "test":
        return "test"
    if any(marker in text for marker in lint_markers):
        return "lint"
    if any(marker in text for marker in build_markers):
        return "build"
    if any(marker in text for marker in file_markers):
        return "file_op"
    if tool_text:
        return "command"
    return "tool_call"


_BOOTSTRAP_CONTEXT_RESERVED_KEYS = frozenset({
    "source",
    "synthetic",
    "epistemic_class",
    "bootstrap_digest",
    "identity_id",
    "agent_id",
    "agent_uuid",
    "uuid",
    "client_session_id",
    "continuity_token",
    "E",
    "I",
    "S",
    "V",
    "coherence",
    "risk_score",
})


class BootstrapStateParams(BaseModel):
    """Subset of process_agent_update fields accepted as a bootstrap check-in
    via start_session.initial_state. All behavioral fields are optional; the server
    fills defaults when absent.

    Agent/client context is allowed, but quarantined under ``context`` so it
    can never become an internal state override. For example,
    ``initial_state={"objective": "...", "workspace": "..."}`` is accepted
    and persisted as context metadata; reserved control fields such as
    ``synthetic`` or ``coherence`` are still rejected.
    """
    model_config = ConfigDict(extra="forbid")

    response_text: Optional[str] = Field(default=None)
    complexity: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    confidence: Optional[float] = Field(default=None, ge=0.0, le=1.0)
    task_type: Optional[TaskType] = Field(default=None)
    ethical_drift: Optional[List[float]] = Field(
        default=None,
        min_length=3,
        max_length=3,
        description="Optional legacy 3-float drift signal [0..1]; omit on normal sessions.",
        json_schema_extra={
            "brief": "Optional legacy 3-float drift signal [0..1]."
        },
    )
    context: Optional[Dict[str, Any]] = Field(
        default=None,
        description=(
            "Optional bootstrap context/provenance metadata. Free-form "
            "initial_state keys are moved here and persisted only as metadata; "
            "they do not affect EISV, calibration, or policy decisions."
        ),
        json_schema_extra={
            "brief": "Optional bootstrap context or provenance metadata."
        },
    )

    @model_validator(mode="before")
    @classmethod
    def quarantine_context_extras(cls, data):
        if not isinstance(data, dict):
            return data
        known = set(cls.model_fields)
        extras = {k: v for k, v in data.items() if k not in known}
        if not extras:
            return data
        reserved = sorted(k for k in extras if k in _BOOTSTRAP_CONTEXT_RESERVED_KEYS)
        if reserved:
            raise ValueError(
                "initial_state context cannot set reserved bootstrap/state "
                f"fields: {reserved}"
            )
        normalized = dict(data)
        context = normalized.get("context")
        if context is None:
            context = {}
        elif not isinstance(context, dict):
            raise ValueError("initial_state.context must be an object")
        else:
            context = dict(context)
        for key in extras:
            context[key] = normalized.pop(key)
        normalized["context"] = context
        return normalized

    @model_validator(mode="after")
    def validate_metadata_bounds(self):
        cls_name = self.__class__.__name__
        _validate_bounded_text(
            self.response_text,
            cls_name=cls_name,
            field_name="response_text",
            max_bytes=EXTRA_STRING_MAX_BYTES,
            forbid_nul=True,
        )
        _validate_finite_float_list(
            self.ethical_drift,
            cls_name=cls_name,
            field_name="ethical_drift",
            max_items=3,
        )
        _validate_metadata_bag(
            self.context,
            cls_name=cls_name,
            field_name="context",
        )
        return self


class GetGovernanceMetricsParams(AgentIdentityMixin):
    """
    Get current governance state and metrics for an agent without updating state.
    """
    # Retained so existing callers still validate. runtime_queries never
    # requests the monitor's nested state dict, so no tier returns it.
    include_state: Union[bool, str, None] = Field(
        default=False,
        description="Retained for compatibility; has no effect on any tier. Use verbosity to choose what is returned. Accepts boolean or string ('true'/'false')."
    )
    lite: Union[bool, str, None] = Field(
        default=True,
        description="If true (default), returns minimal essential metrics only. Set lite=false for full diagnostic data. verbosity, when given, takes precedence."
    )
    # The handler has always honoured three tiers, but only the boolean `lite`
    # was advertised, so an agent wanting more than the minimum could only
    # reach `full` (~15 KB, with convergence and trajectory diagnostics it did
    # not ask for). Advertising the middle tier is the whole fix.
    verbosity: Optional[Literal["minimal", "standard", "full"]] = Field(
        default=None,
        description=(
            "Response tier: 'minimal' (the default, same as lite=true), "
            "'standard' (E/I/S/V, coherence and risk_score as bare values; "
            "the verdict, basin and mode with their meanings; guidance; no "
            "diagnostics; check_working_state carries it under "
            "raw_governance), or 'full' (same as lite=false). Overrides lite "
            "when set."
        ),
        json_schema_extra={
            "brief": (
                "Tier: minimal (default); standard: bare EISV and risk, "
                "verdict/basin/mode with meanings, guidance; full: diagnostics."
            )
        },
    )

    @model_validator(mode='after')
    def coerce_booleans(self):
        if isinstance(self.include_state, str):
            self.include_state = self.include_state.lower() in ('true', '1', 'yes')
        if isinstance(self.lite, str):
            from src.mcp_handlers.support.param_normalization import LITE_TRUE_STRINGS

            self.lite = self.lite.lower() in LITE_TRUE_STRINGS
        return self


class SimulateUpdateParams(AgentIdentityMixin):
    """
    Dry-run governance cycle without persisting state.
    """
    parameters: List[float] = Field(
        default_factory=list,
        description="Agent parameters vector (optional)."
    )
    ethical_drift: List[float] = Field(
        default_factory=lambda: [0.0, 0.0, 0.0],
        description="Ethical drift signals (3 components)."
    )
    response_text: Optional[str] = Field(
        default="",
        description="Agent's response text (optional)."
    )
    complexity: Annotated[Union[float, str, None], _ADVERTISED_UNIT_INTERVAL] = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        description="Estimated task complexity (0-1)."
    )
    confidence: Annotated[Union[float, str, None], _ADVERTISED_UNIT_INTERVAL] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Confidence level for this update (0-1)."
    )
    lite: Union[bool, str, None] = Field(
        default=False,
        description="If true, returns minimalist output."
    )

    @model_validator(mode='before')
    @classmethod
    def coerce_unit_strings(cls, data):
        return _coerce_unit_string_fields(
            data, "complexity", "confidence", alias_hint=_COMPLEXITY_ALIAS_HINT
        )

    @model_validator(mode='after')
    def coerce_types(self):
        if isinstance(self.lite, str):
            self.lite = self.lite.lower() in ('true', '1', 'yes')
        _validate_finite_float_list(
            self.parameters,
            cls_name=self.__class__.__name__,
            field_name="parameters",
            max_items=PARAMETERS_MAX_ITEMS,
        )
        _validate_finite_float_list(
            self.ethical_drift,
            cls_name=self.__class__.__name__,
            field_name="ethical_drift",
            max_items=PARAMETERS_MAX_ITEMS,
        )
        return self


class ToolResultEvidence(BaseModel):
    """Self-reported tool outcome evidence from a recent agent action.

    Self-report — the server treats this as
    `verification_source="agent_reported_tool_result"`. A future server-verified
    primitive will provide `server_observation` outcomes for the subset of
    work the server can independently verify. See spec §1.

    Example: {"tool": "pytest", "summary": "tests passed", "is_bad": false}
    """
    model_config = ConfigDict(extra="forbid")

    kind: ToolResultKind = Field(
        default="tool_call",
        description=(
            "Tool-result category. If omitted, the server infers it from "
            "tool/summary and falls back to command or tool_call."
        ),
    )
    tool: str = Field(..., max_length=64, description="Tool name, NOT 'name'.")
    summary: str = Field(..., max_length=512)
    exit_code: Optional[int] = None
    is_bad: Optional[bool] = Field(
        default=None,
        description=(
            "Whether the tool outcome was bad (true=failure). Note: this is "
            "the inverse of 'success'."
        ),
    )
    prediction_id: Optional[str] = None
    observed_at: Optional[datetime] = None

    @model_validator(mode="before")
    @classmethod
    def reject_success_alias_shape(cls, data):
        if not isinstance(data, dict):
            return data
        if "name" in data and "success" in data:
            raise ValueError(
                "ToolResultEvidence does not accept {name, success}. "
                "Use {tool, summary, is_bad}. "
                "Example: {\"tool\": \"pytest\", \"summary\": \"tests passed\", "
                "\"is_bad\": false}. "
                "The 'kind' field is optional and inferred from tool when omitted."
            )
        return data

    @model_validator(mode="before")
    @classmethod
    def fill_omitted_kind(cls, data):
        if not isinstance(data, dict):
            return data
        if data.get("kind") in (None, ""):
            data = dict(data)
            data["kind"] = _infer_tool_result_kind(
                data.get("tool"),
                data.get("summary", ""),
            )
        return data


# Keys that express a no-write intent on a check-in. A check-in always advances
# state, so a caller who sends one has misread the surface: simulate_update is
# the separate dry-run tool the description names (and the initial tools/list
# does not show it, so a reader of sync_state's description alone cannot tell it
# is a tool), and dry_run is the spelling admin, lifecycle and calibration
# already accept. The middleware deliberately passes undeclared keys through to
# the handler for the S22 provenance callers (params_step.py), so without this
# refusal the flag is ignored and the write commits (dogfood pulse, 2026-10-29).
# Refused by name, not with extra="forbid", to keep that pass-through intact.
CHECKIN_NO_WRITE_INTENT_KEYS = ("simulate_update", "dry_run")

_NO_WRITE_INTENT_MESSAGE = (
    "{key} is not a parameter of this check-in, which always advances state. "
    "To preview a check-in without advancing state, call the separate "
    "simulate_update tool with the same fields (it still appends an audit "
    "event); to read the current verdict without writing, call "
    "check_working_state."
)


class ProcessAgentUpdateParams(AgentIdentityMixin):
    """
    Record a work check-in and get a governance decision.
    """
    idempotency_key: Optional[str] = Field(
        default=None, min_length=1, max_length=200, pattern=r"[\s\S]*\S[\s\S]*",
        description=(
            "Stable key for one submitted check-in. Retry identical content with "
            "this key to recover its original checkpoint without repeating "
            "assessment. Changed content conflicts. Omit for a new record on "
            "every call. Existing identity and lifecycle admission still apply."
        ),
    )
    receipt_only: bool = Field(
        default=False,
        description=(
            "Ask whether this check-in was already accepted, and accept nothing. "
            "Send the same content and idempotency_key as the original call. "
            "Returns its checkpoint with the recorded assessment status, or "
            "CHECKPOINT_NOT_FOUND. No verdict is returned and no assessment runs "
            "(unless include_assessment_result=true is also set)."
        ),
        json_schema_extra={
            "brief": "Check receipt without accepting."
        },
    )
    include_assessment_result: bool = Field(
        default=False,
        description=(
            "With receipt_only=true, attach a read-only assessment_result "
            "(verdict, action, risk_score, coherence, EISV, prediction_id) when "
            "assessment completed, or pending status when still running. "
            "Ignored when receipt_only is false."
        ),
        json_schema_extra={
            "brief": "With receipt_only=true, attach assessment_result."
        },
    )
    parameters: List[float] = Field(
        default_factory=list,
        description="Agent parameters vector (optional, deprecated)."
    )
    ethical_drift: List[float] = Field(
        default_factory=lambda: [0.0, 0.0, 0.0],
        description=(
            "Ethical drift signals (3 components): [primary_drift, declared "
            "coherence_loss, complexity_contribution]. declared coherence_loss "
            "is caller context, not the server's legacy C(V) field."
        ),
        json_schema_extra={
            "brief": "3-element drift signals (optional)."
        },
    )
    response_text: Optional[str] = Field(
        default=None,
        description="Agent's response text (optional, for analysis)"
    )
    complexity: Annotated[Union[float, str, None], _ADVERTISED_UNIT_INTERVAL] = Field(
        default=0.5,
        ge=0.0,
        le=1.0,
        description=(
            "Estimated task complexity, strictly 0-1. The sync_state alias "
            "also accepts named levels "
            "('trivial'|'low'|'medium'|'high'|'very_high'); for 1-10 or "
            "other scales, convert to 0-1 first."
        ),
        json_schema_extra={
            "brief": (
                "Task complexity, strictly 0-1. Check-in aliases also accept "
                "'trivial'|'low'|'medium'|'high'|'very_high'."
            )
        },
    )
    confidence: Annotated[Union[float, str, None], _ADVERTISED_UNIT_INTERVAL] = Field(
        default=None,
        ge=0.0,
        le=1.0,
        description="Confidence level for this update (0-1, optional)."
    )
    epistemic_class: ProcessUpdateEpistemicClass = Field(
        default="agent_report",
        description=(
            "Forward-only storage label for this state row. Defaults to "
            "agent_report. Use substrate_observation for raw measured facts, "
            "substrate_interpretation for hook/tool-derived heuristics, "
            "and prediction for explicit forward claims. Server-authored "
            "bootstrap rows are labeled synthetic internally."
        ),
        json_schema_extra={
            "brief": (
                "Row storage label: agent_report (default), "
                "substrate_observation, substrate_interpretation, prediction."
            )
        },
    )
    response_mode: Literal[
        "auto",
        "compact",
        "mirror",
        "full",
        "minimal",
        "standard",
        "receipt",
        "lite",
        "verbose",
        "interpreted",
    ] = Field(
        default="auto",
        description=(
            "Agent-facing response shape. sync_state defaults to 'receipt'; "
            "process_agent_update to 'auto', which resolves to compact for steady states and mirror "
            "for actionable at-risk/guide/pause states, and also for a "
            "degraded identity binding (tier weak, degraded or refused, or "
            "caller_proven false) and for any response carrying warnings. "
            "'mirror' returns "
            "actionable self-awareness signals. 'full' returns the complete "
            "payload. 'standard' returns a bounded, explained summary for "
            "agent consumption. Compatibility aliases: 'lite' -> compact, "
            "'verbose' -> full, 'interpreted' -> standard. 'minimal' remains "
            "the legacy bare action/EISV shape. 'receipt' (sync_state's default "
            "when nothing else chooses) returns a receipt-sized reply: action, risk_score, "
            "checkpoint, caller_model, and prediction_id, reason, next_action "
            "and verdict_caveat when they apply. An absent next_action in "
            "'receipt' means keep the standard check-in cadence; 'full' "
            "returns everything else. On process_agent_update 'receipt' "
            "returns the compact payload."
        ),
        json_schema_extra={
            "brief": (
                "Response shape: 'receipt' (sync_state default), 'auto' or "
                "'compact' for the digest; 'mirror' for actionable signals; "
                "'full' for everything."
            )
        },
    )
    lite: Union[bool, str, None] = Field(
        default=None,
        description="Boolean alias for response_mode='compact'. Applies only when response_mode is left at 'auto' (an explicit response_mode always wins)."
    )
    include_memory_suggestions: bool = Field(
        default=False,
        description=(
            "Opt in to a KG lookup seeded from this check-in and include a few "
            "matching discovery digests. Defaults to false so check-ins remain "
            "pull-based; use search_shared_memory for deliberate retrieval."
        ),
    )
    auto_export_on_significance: bool = Field(
        default=False,
        description=(
            "If true, write a governance history export whenever this check-in "
            "is judged significant: a risk spike, a coherence drop, a void "
            "threshold crossing, a circuit-breaker trip, or a pause/reject "
            "decision. Defaults to false; use export for a deliberate one-off "
            "dump of the same history."
        ),
    )
    require_strong_identity: Union[bool, str, None] = Field(
        default=False,
        description="If true, reject updates unless identity assurance tier is strong."
    )
    task_type: TaskType = Field(
        default="mixed",
        description="Task type context. Core types: convergent | divergent | mixed. Use 'introspection' for epistemic self-examination where low confidence is appropriate.",
        json_schema_extra={
            "brief": (
                "Task type. Core types: convergent | divergent | mixed; "
                "'introspection' for self-examination."
            )
        },
    )
    trajectory_signature: Optional[dict] = Field(
        default=None,
        description="Trajectory identity signature from anima-mcp."
    )
    sensor_data: Optional[Dict[str, Any]] = Field(
        default=None,
        description=(
            "Optional caller-published sensor measurements. Use `eisv` for a "
            "physical E/I/S/V reading and `afferents` for bounded raw numeric "
            "dimensions such as presence. Raw afferents are recorded as "
            "measurement-only telemetry and never become verdict inputs."
        ),
        json_schema_extra={
            "brief": (
                "Caller-published sensor measurements: `eisv` for a physical "
                "E/I/S/V reading, `afferents` for raw dimensions. Telemetry "
                "only, never a verdict input."
            )
        },
    )
    agent_name: Optional[str] = Field(
        default=None,
        description="Your display name for identity reconnection."
    )
    recent_tool_results: Optional[List[ToolResultEvidence]] = Field(
        None,
        description=(
            "Self-reported tool outcomes from the agent's most recent actions. "
            "Server emits one outcome_event per item (gated by "
 "UNITARES_PHASE5_EVIDENCE_WRITE). ."
        ),
    )
    provenance_context: Dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Optional S22 write-local provenance envelope. Use this visible "
            "object for situating metadata such as harness_type, model_provider, "
            "model, transport, tool_surface, governance_mode, verification_source, "
            "locus, and session-resolution fields. Do not put these fields in "
            "recent_tool_results. Harness adapters may add the versioned "
            "runtime_provenance object with separately sourced exact model, "
            "harness type/version, and adapter version. Descriptive only: never "
            "identity proof, verdict authority, or a policy dispatch key."
        ),
        json_schema_extra={
            "brief": (
                "Situating metadata: harness_type, model_provider, model, "
                "transport, tool_surface, governance_mode, verification_source, "
                "locus. Descriptive only."
            )
        },
    )
    # S22 provenance — compact top-level subset retained for older callers and
    # H5 comparison keys. Richer situating metadata should use
    # provenance_context above so LLM-facing clients have one typed slot instead
    # of stuffing hidden/prose fields into recent_tool_results. r6_dogfood-style
    # internal callers can still pass known S22 fields via extra-field
    # preservation in src/mcp_handlers/middleware/params_step.py.
    comparison_key: Optional[str] = Field(None, description="S22 H5 provenance: stable key for comparing the same bounded task across harnesses")
    task_label: Optional[str] = Field(None, description="S22 H5 provenance: human-readable bounded task label")
    task_outcome: Optional[str] = Field(None, description="S22 H5 provenance: outcome label for the bounded task")
    memory_context: Optional[str] = Field(None, description="S22 provenance: memory/KG/transcript surfaces visible to the writer")
    logprobs: Optional[list] = Field(
        None,
        description=(
            "Optional per-token top-k output logprobs from the inference layer "
            "(OpenAI top_logprobs / Ollama / local models). When present, grounds "
            "S (entropy) at tier-1 ('logprob' source) instead of the heuristic. "
            "Absent for Claude (no logprobs API). Substrate/proxy-supplied — send "
            "a compact top-k per token, e.g. [[lp, lp, ...], ...] or "
            "[{\"top_logprobs\": [{\"logprob\": lp}, ...]}, ...]."
        ),
        json_schema_extra={
            "brief": (
                "Per-token top-k output logprobs, e.g. [[lp, lp, ...], ...]. "
                "Grounds S at tier-1 instead of the heuristic; absent for Claude."
            )
        },
    )

    @model_validator(mode='before')
    @classmethod
    def refuse_no_write_intent_keys(cls, data):
        """Refuse a dry-run flag at its own location, before anything is written.

        Raised as a located ValidationError rather than a bare ValueError so the
        middleware's formatter names the offending key, as it does for any other
        parameter error, instead of an anonymous model-level entry.
        """
        if not isinstance(data, dict):
            return data
        refused = [
            InitErrorDetails(
                type=PydanticCustomError(
                    "no_write_intent_key", _NO_WRITE_INTENT_MESSAGE, {"key": key}
                ),
                loc=(key,),
                input=data[key],
            )
            for key in CHECKIN_NO_WRITE_INTENT_KEYS
            if key in data
        ]
        if refused:
            raise ValidationError.from_exception_data(cls.__name__, refused)
        return data

    @model_validator(mode='before')
    @classmethod
    def validate_passthrough_extras(cls, data):
        """Bound undeclared S22/pass-through extras copied back by params_step."""
        if not isinstance(data, dict):
            return data
        known = set(cls.model_fields) | set(CHECKIN_NO_WRITE_INTENT_KEYS) | _TRUSTED_INTERNAL_EXTRA_KEYS
        extra_keys = [key for key in data if key not in known]
        if len(extra_keys) > EXTRA_PASSTHROUGH_MAX_KEYS:
            _raise_bounds_error(
                cls.__name__,
                "__root__",
                f"extra top-level key count {len(extra_keys)} exceeds max {EXTRA_PASSTHROUGH_MAX_KEYS}",
                reason_code="extra_max_keys",
            )
        extra_map: dict[str, Any] = {}
        for key in extra_keys:
            if not isinstance(key, str) or len(key) > METADATA_KEY_MAX_CHARS:
                _raise_bounds_error(
                    cls.__name__,
                    "__root__",
                    f"extra key must be a string of at most {METADATA_KEY_MAX_CHARS} chars",
                    reason_code="key_max_chars",
                )
            val = data[key]
            if _is_container(val):
                _validate_metadata_bag(val, cls_name=cls.__name__, field_name=key)
                extra_map[key] = val
            elif isinstance(val, str):
                _validate_bounded_text(
                    val,
                    cls_name=cls.__name__,
                    field_name=key,
                    max_bytes=EXTRA_STRING_MAX_BYTES,
                )
                extra_map[key] = val
            else:
                extra_map[key] = _validate_scalar_leaf(
                    val,
                    cls_name=cls.__name__,
                    field_name=key,
                    allow_non_finite_floats=False,
                )
        if extra_map:
            _validate_metadata_bag(extra_map, cls_name=cls.__name__, field_name="__root__")
        return data

    @model_validator(mode='before')
    @classmethod
    def coerce_unit_strings(cls, data):
        return _coerce_unit_string_fields(
            data, "complexity", "confidence", alias_hint=_COMPLEXITY_ALIAS_HINT
        )

    @model_validator(mode='after')
    def coerce_types(self):
        response_aliases = {
            "lite": "compact",
            "verbose": "full",
            "interpreted": "standard",
        }
        self.response_mode = response_aliases.get(self.response_mode, self.response_mode)

        # `lite` is a boolean alias for response_mode='compact'. Accept a real
        # bool OR a truthy string — previously only the string form was honored,
        # so an actual JSON `lite: true` was silently ignored. Only applies when
        # response_mode is still 'auto', so an explicit response_mode always wins.
        if self.lite is not None:
            lite_on = self.lite if isinstance(self.lite, bool) else (
                str(self.lite).lower() in ('true', '1', 'yes')
            )
            if lite_on and self.response_mode == "auto":
                self.response_mode = "compact"
        if isinstance(self.require_strong_identity, str):
            self.require_strong_identity = self.require_strong_identity.lower() in ('true', '1', 'yes')

        cls_name = self.__class__.__name__
        _validate_finite_float_list(
            self.parameters,
            cls_name=cls_name,
            field_name="parameters",
            max_items=PARAMETERS_MAX_ITEMS,
        )
        _validate_finite_float_list(
            self.ethical_drift,
            cls_name=cls_name,
            field_name="ethical_drift",
            max_items=PARAMETERS_MAX_ITEMS,
        )
        for s22_str_field in ("comparison_key", "task_label", "task_outcome", "memory_context"):
            _validate_bounded_text(
                getattr(self, s22_str_field),
                cls_name=cls_name,
                field_name=s22_str_field,
                max_bytes=EXTRA_STRING_MAX_BYTES,
            )
        _validate_metadata_bag(
            self.provenance_context,
            cls_name=cls_name,
            field_name="provenance_context",
        )
        _validate_metadata_bag(
            self.trajectory_signature,
            cls_name=cls_name,
            field_name="trajectory_signature",
        )
        # Embodied sensor telemetry is fail-open on hardware NaN/Inf readings
        # (filtered downstream by eisv_telemetry._number), while structural/size
        # bounds still apply.
        _validate_metadata_bag(
            self.sensor_data,
            cls_name=cls_name,
            field_name="sensor_data",
            allow_non_finite_floats=True,
        )
        return self


class OutcomeEventParams(AgentIdentityMixin):
    """Outcome record parameters."""
    outcome_type: Literal["drawing_completed", "drawing_abandoned", "test_passed", "test_failed", "tool_rejected", "task_completed", "task_failed", "trajectory_validated", "dialectic_resolved", "watcher_finding_confirmed", "watcher_finding_dismissed"] = Field(..., description="Type of outcome event")
    outcome_score: Optional[float] = Field(None, description="Quality score 0.0 (worst) to 1.0 (best). Inferred from type if omitted.")
    is_bad: Optional[bool] = Field(None, description="Whether this is a negative outcome. Inferred from type if omitted.")
    detail: Optional[Dict[str, Any]] = Field(None, description="Type-specific metadata (e.g., mark_count, test_name, error_message)")
    confidence: Optional[float] = Field(None, ge=0.0, le=1.0, description="Agent confidence at outcome time (0-1). Looked up from last check-in if omitted.")
    prediction_id: Optional[str] = Field(None, description="Tactical prediction id from a prior process_agent_update response. When provided, the registered confidence for that id is used instead of the temporal proxy fallback.")
    agent_id: Optional[str] = Field(None, description="Agent ID. Falls back to session-bound agent_id if omitted.")
    decision_action: Optional[str] = Field(None, description="The decision the agent took (e.g. 'proceed', 'pause'). Used by sequential calibration tracking; for test_passed/test_failed defaults to 'proceed'.")
    session_id: Optional[str] = Field(None, description="Optional session id; falls back to client_session_id and then to context.")
    verification_source: Literal[
        "agent_reported_tool_result",
        "server_observation",
        "external_signal",
    ] = Field(
        "agent_reported_tool_result",
        description=(
            "Provenance of this outcome. v1 default is agent_reported_tool_result. "
            "server_observation reserved for v2 server-verified primitive (KG writes, "
            "dialectic verdicts, state transitions). external_signal for CI webhooks etc."
        ),
    )
    include_semantics: Union[bool, str, None] = Field(
        default=False,
        description=(
            "If true, the response's eisv_snapshot carries the full EISV ontology "
            "(state_semantics role table + hierarchy). Default false returns a lite "
            "confirmation-sized snapshot. Alias: response_mode='full'."
        ),
    )
    response_mode: Optional[Literal["lite", "full"]] = Field(
        default=None,
        description="'full' is an alias for include_semantics=true; 'lite' (default) returns the small snapshot.",
    )

    @model_validator(mode="after")
    def validate_outcome_metadata_bounds(self):
        if self.outcome_score is not None and not math.isfinite(self.outcome_score):
            _raise_bounds_error(
                self.__class__.__name__,
                "outcome_score",
                "contains non-finite float",
                reason_code="non_finite_float",
            )
        _validate_metadata_bag(
            self.detail,
            cls_name=self.__class__.__name__,
            field_name="detail",
        )
        return self


class CirsProtocolParams(AgentIdentityMixin):
    """Parameters for cirs_protocol"""
    # Deliberately NO ACTION_FIELDS. The declaration means "which of these flat
    # parameters belongs to which action" (schemas/router_actions.py), and this
    # tool cannot answer that with an action-keyed map: `protocol` selects the
    # sub-handler and every parameter here is scoped by PROTOCOL, not by action
    # (`severity` is void_alert's, `target_agent_id` is coherence_report's and
    # boundary_contract's). An action-keyed union therefore describes no single
    # call. Declaring one was tried and reverted in review: it flipped
    # describe_tool into narrowing mode, where `narrow_schema_to_action` pins
    # `action` and leaves `protocol` its full enum, so the per-action view
    # asserted pairs the handlers refuse (protocol="void_alert", action="list"),
    # named `target_agent_id` for the three query protocols that ignore it, and
    # presented `set`/`respond`/`status` as parameterless. It also added an
    # unknown-action refusal where the full schema used to be returned. Without
    # it describe_tool serves the flat union and claims nothing about
    # applicability, which is true. A per-(protocol, action) declaration would
    # need a second selector in router_actions.py; until then the mapping lives
    # in the `action` description below and in docs/guides/CIRS_PROTOCOL.md.
    # tests/test_router_action_fields.py::_TWO_LEVEL_TOOLS records the exemption.
    #
    # Every key a selectable protocol's handler reads IS declared, grouped
    # below by the protocol that reads it, with the handler's own default where
    # it has one; each description names its (protocol, action). Two reasons,
    # both load-bearing. The MCP wrapper builds FastMCP's argument model from
    # these properties and drops any other key before dispatch: REST and
    # in-process callers are merged back by the middleware, the /mcp/ transport
    # is not, so until #2183 a /mcp/ caller's since_hours, action_id or
    # trust_default never reached the handler. And the middleware hands the
    # handler every declared field, None included, so a declared field's
    # default is what the handler receives when the caller omits it: `limit`
    # declared as Optional[int] = None reached `int(arguments.get("limit", 50))`
    # as None, and every query action failed with a TypeError through dispatch
    # on every transport. A field declared with no default must therefore be
    # one its handler reads None-safely. tests/test_cirs_protocol_wire_params.py
    # holds this field list and its defaults to the keys the handlers read.
    protocol: Literal["void_alert", "state_announce", "coherence_report", "boundary_contract", "governance_action"] = Field(
        ...,
        description=(
            "Which CIRS protocol to use. coherence_report is the historical name "
            "for provenance-tagged pairwise state similarity; v2 excludes legacy C(V)."
        ),
    )
    action: Optional[str] = Field(
        None,
        description=(
            "Sub-action within the selected protocol. void_alert and "
            "state_announce take emit or query; coherence_report takes compute "
            "or query; boundary_contract takes set, get or list; "
            "governance_action takes initiate, respond, query or status. A "
            "protocol answers an action outside its own set with valid_actions."
        ),
        json_schema_extra={
            "brief": (
                "Sub-action within the chosen protocol: emit, query, compute, "
                "set, get, list, initiate, respond or status."
            )
        },
    )
    target_agent_id: Optional[str] = Field(
        None,
        description=(
            "The other agent: coherence_report compute (and an optional query "
            "filter), boundary_contract get, governance_action initiate."
        ),
    )
    limit: int = Field(
        50,
        description="Max results for void_alert, state_announce and coherence_report query. Default 50.",
    )
    # --- void_alert ---
    severity: Optional[Literal["warning", "critical"]] = Field(
        None,
        description="Alert severity for void_alert emit. Omit to auto-detect it from the void threshold.",
    )
    context_ref: Optional[str] = Field(
        None,
        description="Free-form reference attached to a void_alert emit (a task, file or ticket).",
    )
    filter_agent_id: Optional[str] = Field(
        None,
        description="Only alerts from this agent (void_alert query).",
    )
    filter_severity: Optional[str] = Field(
        None,
        description="Only alerts of this severity, warning or critical (void_alert query).",
    )
    since_hours: float = Field(
        1.0,
        description="Look-back window in hours for void_alert query. Default 1.0.",
    )
    # --- state_announce ---
    include_trajectory: bool = Field(
        True,
        description="Attach the trajectory signature to a state_announce emit. Default true.",
    )
    agent_ids: Optional[List[str]] = Field(
        None,
        description="Only announcements from these agents (state_announce query).",
    )
    regime: Optional[str] = Field(
        None,
        description=(
            "Only announcements in this regime: divergence, transition, "
            "convergence or stable (state_announce query)."
        ),
    )
    max_risk: Optional[float] = Field(
        None,
        description="Only announcements at or below this risk score (state_announce query).",
    )
    min_coherence: Optional[float] = Field(
        None,
        description=(
            "Retired filter that state_announce query refuses with "
            "UNSUPPORTED_COHERENCE_FILTER; filter by max_risk, regime or "
            "agent_ids instead. Declared so the refusal reaches the caller on "
            "every transport rather than the filter being silently ignored."
        ),
    )
    # --- coherence_report ---
    source_agent_id: Optional[str] = Field(
        None,
        description="Only reports computed by this agent (coherence_report query).",
    )
    min_similarity: Optional[float] = Field(
        None,
        description="Only reports at or above this similarity score (coherence_report query).",
    )
    # --- boundary_contract ---
    trust_default: str = Field(
        "partial",
        description=(
            "Default trust level for peers: full, partial, observe or none "
            "(boundary_contract set). Default partial."
        ),
    )
    trust_overrides: Dict[str, str] = Field(
        {},
        description=(
            "Per-agent trust levels overriding trust_default, agent id to "
            "level (boundary_contract set)."
        ),
    )
    void_response_policy: str = Field(
        "notify",
        description=(
            "How peers should respond to your void alerts: notify, assist, "
            "isolate or coordinate (boundary_contract set). Default notify."
        ),
    )
    max_delegation_complexity: float = Field(
        0.5,
        description=(
            "Highest task complexity you accept by delegation, 0-1, clamped "
            "(boundary_contract set). Default 0.5."
        ),
    )
    accept_coherence_threshold: float = Field(
        0.4,
        description=(
            "Lowest peer coherence you accept work from, 0-1, clamped "
            "(boundary_contract set). Default 0.4."
        ),
    )
    # --- governance_action ---
    action_type: Optional[str] = Field(
        None,
        description=(
            "Intervention to initiate: void_intervention, coherence_boost, "
            "delegation_request, delegation_response or coordination_sync "
            "(governance_action initiate)."
        ),
        # The enum is the description, and the full sentence overruns the
        # advertised budget (src/schema_brief.py); the brief keeps every value.
        json_schema_extra={
            "brief": (
                "governance_action initiate: void_intervention, coherence_boost, "
                "delegation_request, delegation_response or coordination_sync."
            )
        },
    )
    payload: Dict[str, Any] = Field(
        {},
        description="Free-form data carried by the intervention (governance_action initiate).",
    )
    action_id: Optional[str] = Field(
        None,
        description="Id of the governance action to answer or look up (governance_action respond, status).",
    )
    accept: bool = Field(
        False,
        description="Accept (true) or reject (false) the governance action (governance_action respond). Default false.",
    )
    response_data: Dict[str, Any] = Field(
        {},
        description="Free-form data returned with the response (governance_action respond).",
    )
    as_initiator: bool = Field(
        True,
        description="Include actions you initiated (governance_action query). Default true.",
    )
    as_target: bool = Field(
        True,
        description="Include actions targeting you (governance_action query). Default true.",
    )
    status_filter: Optional[str] = Field(
        None,
        description="Only actions in this status: pending, accepted or rejected (governance_action query).",
    )


class ValidateFilePathParams(AgentIdentityMixin):
    """Parameters for validate_file_path"""
    file_path: str = Field(..., description="File path to validate against project policies")


class GetWorkspaceHealthParams(AgentIdentityMixin):
    """Parameters for get_workspace_health"""
    pass


class CallModelParams(AgentIdentityMixin):
    """Parameters for call_model"""
    prompt: str = Field(..., description="The prompt/question to send to the model (required)")
    model: str = Field("auto", description="Model to use. For ollama: a model the configured local endpoint serves (default UNITARES_MODEL_ID; none is built in). For hf: model IDs like 'deepseek-ai/DeepSeek-R1' or 'Qwen/Qwen2.5-72B-Instruct'. Default: auto")
    provider: Literal["auto", "hf", "ollama"] = Field("auto", description="Provider to use. Options: auto (ollama first, hf fallback), hf (the Hugging Face router), ollama (the configured local endpoint: an OpenAI-compatible server, Ollama by default). Default: auto")
    host_id: Optional[str] = Field(
        None,
        description=(
            "Optional inference host id from list_inference_hosts. When set, "
            "routes through that host and fails closed if unavailable."
        ),
    )
    task_type: Literal["reasoning", "generation", "analysis"] = Field("reasoning", description="Type of task. Options: reasoning, generation, analysis. Default: reasoning")
    max_tokens: float = Field(500, description="Maximum tokens in response. Default: 500")
    temperature: float = Field(0.7, description="Temperature (creativity). Range: 0.0-1.0. Default: 0.7")
    privacy: Literal["local", "auto", "cloud"] = Field("local", description="Privacy mode. Options: local (Ollama, default), auto (system chooses), cloud (external providers)")


#: The per-tool budget many MCP clients give one call (the client in #2285
#: did). A client that gives up first receives a bare transport error with no
#: execution id, so delegate_inference's default must answer inside it.
DELEGATE_INFERENCE_CLIENT_BUDGET_S = 60
#: Seconds of that budget kept free for serialising and delivering the reply.
DELEGATE_INFERENCE_RESPONSE_HEADROOM_S = 5
#: Seconds past timeout_s that one call may spend on host resolution, the
#: spawn request and a stalled await before it answers anyway. Every call
#: answers within timeout_s plus this: it is one wall-clock deadline that the
#: per-request HTTP timeouts are clipped to, not added to.
DELEGATE_INFERENCE_OVERHEAD_S = 10
#: delegate_inference's default timeout_s: the server-side await window, and
#: the child's runtime budget, when the caller names none. Derived so the
#: whole default call, overhead included, ends inside the client budget with
#: the headroom to spare. A larger value stays accepted for clients that wait
#: longer (the Python SDK sizes its transport timeout to timeout_s + 75).
DELEGATE_INFERENCE_DEFAULT_TIMEOUT_S = (
    DELEGATE_INFERENCE_CLIENT_BUDGET_S
    - DELEGATE_INFERENCE_RESPONSE_HEADROOM_S
    - DELEGATE_INFERENCE_OVERHEAD_S
)


class DelegateInferenceParams(AgentIdentityMixin):
    """Parameters for long-running strong-model delegation."""
    prompt: str = Field(
        ...,
        min_length=1,
        max_length=100_000,
        description="Prompt to send to the operator-authorized strong model.",
    )
    host_id: Optional[str] = Field(
        None,
        min_length=1,
        max_length=128,
        description=(
            "Optional long-running host adapter to invoke. Omission uses the "
            "deployment's consult.thorough.prefer order, or the only enabled, "
            "configured and available delegate host. Missing or ambiguous "
            "selection refuses with setup guidance; no vendor is the default. "
            "All supported subscription-CLI adapters remain opt-in."
        ),
    )
    model: Optional[str] = Field(
        None,
        description=(
            "Optional model alias or exact identifier for the selected host. "
            "When omitted, the operator/CLI default selects the model; exact "
            "models actually used are returned in provenance where the CLI "
            "reports them."
        ),
    )
    task_type: Literal["reasoning", "review", "summarize"] = Field(
        "reasoning",
        description="Advisory task classification.",
    )
    timeout_s: int = Field(
        DELEGATE_INFERENCE_DEFAULT_TIMEOUT_S,
        ge=5,
        le=420,
        description=(
            "Seconds the server waits for the delegated CLI's answer; the "
            "orchestrator stops the child 30s after that. The default 45 "
            "fits an MCP client that gives one tool call ~60s, a common "
            "limit: on timeout you get the structured failure with the "
            "execution id. Set a larger value only when your client's own "
            "per-tool timeout exceeds it by ~15s; otherwise the client gives "
            "up first, sees no execution id, and the child runs on."
        ),
    )


def council_host_ids(value: Any) -> Any:
    """consult's host_ids as a list where text can be read as one.

    REST and use_tool deliver a list typed into a text field as JSON text,
    which /mcp/ parses itself. A lone host id becomes a one-item list, so the
    handler refuses it with the valid hosts. /mcp/ builds its argument model
    from the advertised schema, which has no string branch, so there a lone
    host id fails as a parameter error before this runs. The handler applies
    the same reading for direct callers.
    """
    if isinstance(value, str):
        if value.lstrip().startswith("["):
            try:
                return json.loads(value)
            except ValueError:
                return value
        return [value]
    return value


def council_models(value: Any) -> Any:
    """consult's per-host models map, accepting JSON text on REST/use_tool."""
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith("{"):
            try:
                return json.loads(stripped)
            except ValueError:
                return value
    return value


class ConsultParams(AgentIdentityMixin):
    """Bounded policy surface for advisory model consultation."""

    model_config = ConfigDict(extra="forbid")

    host_id: Optional[str] = Field(
        None,
        min_length=1,
        max_length=128,
        description=(
            "Pin an existing advisory host (an id from list_inference_hosts that "
            "accepts consult); omitted means automatic routing. "
            "Omitted effort follows the host: standard for Ollama/HF, thorough for CLI. External "
            "hosts require cloud_allowed; allow_degraded must be false. No peer "
            "or local fallback occurs when a host is pinned."
        ),
        json_schema_extra={"brief": "Pin one host; effort follows it."},
    )
    # No size bounds here: the handler refuses a wrong size with the valid
    # host ids and a recovery, which a schema error cannot carry.
    host_ids: Optional[List[str]] = Field(
        None,
        description=(
            "Ask 2 or 3 distinct CLI hosts (claude:host-adapter, "
            "codex:host-adapter, antigravity:host-adapter, hermes:host-adapter, "
            "muse:host-adapter, grok:host-adapter, opencode:host-adapter) "
            "the same brief in parallel; each answer comes back separately under "
            "members, with its own audit record. Needs cloud_allowed; effort is "
            "thorough, allow_degraded false, and host_id unset. Nothing combines "
            "the answers. No fallback or same-family exclusion: you choose the hosts."
        ),
        json_schema_extra={"brief": "2-3 CLI hosts in parallel; needs cloud_allowed."},
    )

    brief: str = Field(
        ...,
        min_length=1,
        max_length=32_000,
        description=(
            "Question and all material for advisory model help. Without "
            "project_dir the host is sent only this text, not your files or local "
            "paths: paste the relevant file contents or diff."
        ),
        json_schema_extra={"brief": "Question and material to judge."},
    )
    project_dir: Optional[str] = Field(
        None,
        min_length=1,
        max_length=4096,
        description=(
            "Let the claude and codex hosts read one project, read-only, besides "
            "the brief: the absolute path of a project the operator listed, or of "
            "a git working copy of one. All its files except .git, .env files and "
            ".unitares can go to the provider, so omit it unless the question "
            "needs the code. Git history is not readable: paste the diff. Needs "
            "thorough effort, cloud_allowed, no allow_degraded, and a caller on "
            "the server's machine. In host_ids, antigravity, hermes, muse, "
            "grok and opencode answer from the brief."
        ),
        json_schema_extra={"brief": "Listed project for claude/codex."},
    )
    model: Optional[str] = Field(
        None,
        min_length=1,
        max_length=200,
        description=(
            "Model for the local standard lane (a model list_inference_hosts "
            "reports for ollama:local; unlisted IDs fail with MODEL_NOT_SERVED) "
            "or for a pinned thorough CLI host_id within that host's own model "
            "family (opencode:host-adapter stays pinned to the operator's free "
            "DeepSeek model). Refused on hf:router, automatic thorough calls "
            "without host_id, and host_ids (use models for host_ids)."
        ),
        json_schema_extra={"brief": "Model for local or pinned CLI host."},
    )
    models: Optional[Dict[str, str]] = Field(
        None,
        description=(
            "Per-host model overrides for host_ids calls, mapping each chosen "
            "host_id to a model within that host's own model family "
            "(opencode:host-adapter stays pinned to the operator's free DeepSeek "
            "model). Keys must appear in host_ids; omitted hosts use their "
            "defaults. Refused without host_ids or alongside model."
        ),
        json_schema_extra={"brief": "host_ids {host_id: model} map."},
    )
    timeout_s: Optional[int] = Field(
        None,
        ge=5,
        le=420,
        description=(
            "Optional per-attempt wait cap in seconds (5-420). Omitted uses "
            "the lane default (provider timeout for standard; 240s for thorough, "
            "360s with project_dir or antigravity:host-adapter). Use a smaller "
            "value (e.g. 45) when your MCP client enforces a shorter tool "
            "timeout so the server returns a structured timeout with execution_id."
        ),
        json_schema_extra={"brief": "Optional wait cap in seconds (5-420)."},
    )
    purpose: Literal["answer", "critique", "summarize", "generate"] = Field(
        "answer",
        description=(
            "Desired advisory operation. critique remains model advice, not a "
            "governed peer-review verdict."
        ),
        json_schema_extra={"brief": "Advisory mode (never a verdict)."},
    )
    effort: Literal["standard", "thorough"] = Field(
        # host_id and host_ids are declared first, so they are validated before
        # this factory. Keep the schema free of an unconditional default:
        # clients must not insert standard before we can infer a selected CLI
        # host's lane.
        default_factory=lambda data: (
            "thorough" if data.get("host_ids") is not None or data.get("host_id") in (
                "claude:host-adapter",
                "codex:host-adapter",
                "antigravity:host-adapter",
                "hermes:host-adapter",
                "muse:host-adapter",
                "grok:host-adapter",
                "opencode:host-adapter",
            ) else "standard"
        ),
        description=(
            "Omit to infer from host_id (thorough for host_ids), or use standard "
            "when no host is selected. "
            "standard uses HTTP inference; thorough uses the operator-authorized CLI lane. "
            "An explicit value must match the selected host. Neither is a latency SLA."
        ),
        json_schema_extra={"brief": "Omit: thorough for host_ids/CLI, else standard."},
    )
    privacy: Literal["local", "cloud_allowed"] = Field(
        "local",
        description=(
            "local confines routing to the configured local inference service; "
            "cloud_allowed permits, but does not require, external processing."
        ),
        json_schema_extra={"brief": "local (default) or cloud_allowed."},
    )
    allow_degraded: bool = Field(
        False,
        description=(
            "Allow thorough effort to fall back to standard local inference. "
            "This never weakens the requested privacy policy."
        ),
        json_schema_extra={"brief": "Allow fallback to standard local."},
    )
    response_mode: Literal["compact", "full"] = Field(
        "compact",
        description=(
            "compact returns the advisory result and policy outcome; full adds "
            "a single diagnostics object with route and inference provenance."
        ),
        json_schema_extra={"brief": "compact (default) or full."},
    )

    @field_validator("host_ids", mode="before")
    @classmethod
    def host_ids_from_json_text(cls, value: Any) -> Any:
        return council_host_ids(value)

    @field_validator("models", mode="before")
    @classmethod
    def models_from_json_text(cls, value: Any) -> Any:
        return council_models(value)

    @field_validator("model")
    @classmethod
    def model_must_not_be_blank(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            raise ValueError("model must contain non-whitespace text")
        return normalized

    @field_validator("brief")
    @classmethod
    def brief_must_not_be_blank(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("brief must contain non-whitespace text")
        return normalized


class ListInferenceHostsParams(AgentIdentityMixin):
    """Parameters for list_inference_hosts"""
    include_unconfigured: bool = Field(
        False,
        description=(
            "Include all registered hosts, including unconfigured adapters. "
            "By default, list configured hosts only; inspect available and "
            "cooldown before selecting one."
        ),
    )
    provider_kind: Optional[str] = Field(
        None,
        description=(
            "Optional provider kind filter, e.g. ollama, hf, codex_host_adapter, "
            "claude_host_adapter, antigravity_host_adapter, hermes_host_adapter, "
            "muse_host_adapter, grok_host_adapter, opencode_host_adapter."
        ),
    )


class DescribeInferenceHostParams(AgentIdentityMixin):
    """Parameters for describe_inference_host"""
    host_id: str = Field(
        ...,
        description=(
            "Inference host id returned by list_inference_hosts, e.g. "
            "ollama:local or hf:router."
        ),
    )
