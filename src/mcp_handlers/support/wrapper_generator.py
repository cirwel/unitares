"""
Typed Wrapper Generator for MCP Tools

Generates wrapper functions with explicit typed signatures from JSON schemas.
This allows FastMCP to infer correct schemas without kwargs wrapping.

Benefits:
- Claude.ai sends parameters directly (no kwargs wrapper needed)
- CLI's kwargs wrapping still works (dispatch_tool unwraps)
- Proper IDE/client autocomplete from typed signatures
- Schema metadata (descriptions, enums) preserved on the argument model

What the signature does NOT decide is the schema ``/mcp/`` advertises. The
schema FastMCP derives from it loses bounds, concrete defaults and ``$defs``,
so ``src/tool_registration.py`` replaces the registered tool's ``parameters``
with the catalog schema after registration (``_advertise_catalog_schema``).
The signature still decides what FastMCP accepts before dispatch.
"""

import difflib
import inspect
import json
import logging
from typing import Annotated, Any, Callable, Optional, Union

from pydantic import ConfigDict, Field
logger = logging.getLogger(__name__)

def create_typed_wrapper(
    tool_name: str,
    input_schema: dict,
    get_handler: Callable,
    inject_session: bool = False,
    session_extractor: Optional[Callable] = None,
) -> Callable:
    """
    Create a wrapper function with explicit typed parameters from JSON schema.
    
    Args:
        tool_name: Name of the tool being wrapped
        input_schema: JSON Schema defining the tool's parameters
        get_handler: Function that returns the actual handler (e.g., get_tool_wrapper)
        inject_session: Whether to inject session_id from context
        session_extractor: Function to extract session_id from context (ctx -> str)
    
    Returns:
        Async function with typed signature that FastMCP can introspect. The
        argument model FastMCP builds from it is the pre-dispatch validation
        boundary; the schema it derives from that model is not what ``/mcp/``
        advertises — the registrar swaps in ``input_schema`` itself afterwards
        (see the module docstring).
    """
    properties = input_schema.get("properties", {})
    required = set(input_schema.get("required", []))

    # Build parameter info for signature, preserving schema metadata
    param_info = []
    for param_name, param_def in properties.items():
        param_type = _resolve_param_type(param_def)
        is_required = param_name in required
        description = param_def.get("description")
        enum_values = param_def.get("enum")
        param_info.append((param_name, param_type, is_required, description, enum_values))
    
    # Generate the wrapper dynamically
    if inject_session:
        wrapper = _create_session_wrapper(tool_name, param_info, get_handler, session_extractor)
    else:
        wrapper = _create_simple_wrapper(tool_name, param_info, get_handler)
    
    # Set function metadata for FastMCP introspection
    wrapper.__name__ = tool_name
    wrapper.__qualname__ = tool_name
    
    return wrapper

#: Where the argument model hands the wrapper the names it dropped. A key the
#: transport never sends: a caller-sent copy is itself an unknown argument and
#: is replaced by the model's own list.
DROPPED_ARGUMENTS_KEY = "__unitares_dropped_arguments__"

#: Bounds on what a notice echoes back, so a caller that sends a large object
#: of stray keys does not get it reflected at full size.
_MAX_NAMES_REPORTED = 20
_MAX_NAME_LENGTH = 64


def _bounded_names(names: list[str]) -> list[str]:
    return [str(name)[:_MAX_NAME_LENGTH] for name in sorted(names)[:_MAX_NAMES_REPORTED]]


def unknown_parameters_notice(
    tool_name: str, dropped: Any, declared: Any
) -> Optional[dict[str, Any]]:
    """The ``unknown_parameters`` block for names the tool's schema lacks.

    ``declared`` is the tool's parameter names. A dropped name close to one of
    them (``discovery_ld`` for ``discovery_id``) gets a suggestion, because a
    misspelling is the usual way a caller sends a name the tool does not have.
    """
    if not isinstance(dropped, (list, tuple)) or not dropped:
        return None
    strings = [n for n in dropped if isinstance(n, str)]
    names = _bounded_names(strings)
    if not names:
        return None
    known = [n for n in (declared or ()) if isinstance(n, str)]
    did_you_mean = {}
    for name in names:
        close = difflib.get_close_matches(name, known, n=1, cutoff=0.75)
        if close:
            did_you_mean[name] = close[0]
    notice: dict[str, Any] = {
        "names": names,
        "note": (
            f"{tool_name} has no parameter by these names, so they were dropped "
            "before the call ran and nothing was read from them. "
            f"describe_tool(tool_name='{tool_name}') lists its parameters."
        ),
    }
    if len(strings) > len(names):
        notice["truncated_from"] = len(strings)
    if did_you_mean:
        notice["did_you_mean"] = did_you_mean
    return notice


def attach_unknown_parameters(result: Any, notice: Optional[dict[str, Any]]) -> Any:
    """Add ``unknown_parameters`` to a JSON-object result, success or refusal.

    Unlike ``unused_parameters`` this also rides a refusal: a call refused for
    a missing ``discovery_id`` that sent ``discovery_ld`` is the case the
    notice exists for. Takes the wrapper's dict or the one text block the
    ``/mcp/`` registrar renders it to; anything else is returned untouched.
    """
    if not notice:
        return result
    try:
        if isinstance(result, dict):
            if "unknown_parameters" not in result:
                result["unknown_parameters"] = notice
            return result
        text = getattr(result, "text", None)
        if not isinstance(text, str):
            return result
        payload = json.loads(text)
        if not isinstance(payload, dict) or "unknown_parameters" in payload:
            return result
        payload["unknown_parameters"] = notice
        import pydantic_core

        return type(result)(
            type="text",
            text=pydantic_core.to_json(payload, fallback=str).decode(),
        )
    except Exception as exc:  # a notice must never break a call
        logger.debug("unknown-parameter notice skipped: %s", exc)
        return result


def enable_extra_argument_passthrough(
    tool: Any, allowed: Optional[frozenset[str]] = None
) -> bool:
    """Preserve unknown top-level MCP arguments through FastMCP validation.

    FastMCP builds an internal Pydantic argument model from a wrapper's
    signature and, by default, Pydantic ignores keys that are not named in that
    signature. UNITARES' dispatch middleware already preserves extra fields
    after its own Pydantic validation, but internal S22/R6 callers need those
    fields to survive FastMCP's earlier validation boundary first.

    This helper intentionally leaves the public/listed tool schema unchanged;
    it only swaps the registered FastMCP tool's internal argument model for a
    subclass with ``extra='allow'`` whose ``model_dump_one_level`` includes the
    retained extras.

    With ``allowed``, only extras named there survive; any other unknown key
    is dropped exactly as FastMCP would drop it without passthrough, and its
    name is handed to the wrapper under ``DROPPED_ARGUMENTS_KEY`` so the
    response can say it was dropped. ``allowed=frozenset()`` therefore keeps
    the SDK's behaviour (every unknown key dropped) and adds only the notice;
    the registrars apply it to every tool without a passthrough of its own.
    """
    fn_metadata = getattr(tool, "fn_metadata", None)
    arg_model = getattr(fn_metadata, "arg_model", None)
    if fn_metadata is None or arg_model is None:
        return False
    if getattr(arg_model, "__unitaires_extra_passthrough_enabled__", False):
        return False

    base_config = dict(getattr(arg_model, "model_config", {}) or {})

    class ExtraPassthroughArgModel(arg_model):  # type: ignore[misc, valid-type]
        __unitaires_extra_passthrough_enabled__ = True
        model_config = ConfigDict(**{**base_config, "extra": "allow"})

        def model_dump_one_level(self) -> dict[str, Any]:
            values = super().model_dump_one_level()
            extras = dict(getattr(self, "__pydantic_extra__", None) or {})
            # Preserve wrapped review selectors before filtering extras. Do
            # not pass kwargs wholesale through the typed tool's allowlist.
            if "kwargs" in extras and getattr(tool, "name", None) == "request_review":
                from ..middleware.params_step import unwrapped_view

                extras = unwrapped_view(extras)
            # A caller-sent copy of the reserved key is never passed on, even
            # by a full passthrough: the wrapper would read it as this model's
            # list and name arguments that were in fact read. It is dropped
            # and named like any other unknown argument.
            dropped = []
            if DROPPED_ARGUMENTS_KEY in extras:
                extras.pop(DROPPED_ARGUMENTS_KEY)
                dropped.append(DROPPED_ARGUMENTS_KEY)
            if allowed is not None:
                dropped += [k for k in extras if k not in allowed]
                extras = {k: v for k, v in extras.items() if k in allowed}
            values.update(extras)
            if dropped:
                values[DROPPED_ARGUMENTS_KEY] = dropped
            return values

    ExtraPassthroughArgModel.__name__ = f"{arg_model.__name__}ExtraPassthrough"
    ExtraPassthroughArgModel.__qualname__ = ExtraPassthroughArgModel.__name__
    ExtraPassthroughArgModel.model_rebuild(force=True)
    fn_metadata.arg_model = ExtraPassthroughArgModel
    return True


def _resolve_param_type(param_def: dict) -> Any:
    """Resolve a JSON Schema parameter definition to a Python type.

    Handles simple ``{"type": "string"}``, Pydantic-generated ``{"anyOf": [...]}``
    union schemas, and nested anyOf (e.g. ``Union[float, str, None]`` with
    constraints generates ``anyOf: [{anyOf: [{number}, {string}], ge: ...}, {null}]``).
    """
    any_of = param_def.get("anyOf")
    if any_of:
        types = []
        has_null = False
        for variant in any_of:
            vtype = variant.get("type")
            if vtype == "null":
                has_null = True
            elif "$ref" in variant:
                # Pydantic emits nested BaseModel fields as $ref entries. FastMCP
                # only needs the Python wrapper to accept a JSON object here; the
                # handler's Pydantic schema performs the nested validation later.
                types.append(dict)
            elif vtype:
                variant_type = _json_type_to_python(vtype)
                if variant.get("enum"):
                    # Optional Literal schemas put enum inside anyOf. Keep it
                    # on that branch, so null remains a valid separate option.
                    variant_type = Annotated[
                        variant_type, Field(json_schema_extra={"enum": variant["enum"]})
                    ]
                types.append(variant_type)
            elif variant.get("properties") is not None:
                types.append(dict)
            elif "anyOf" in variant:
                # Nested anyOf (Pydantic wraps constrained unions this way)
                inner = _resolve_param_type(variant)
                if inner is not None:
                    types.append(inner)
        if not types:
            base = str
        elif len(types) == 1:
            base = types[0]
        else:
            # Flatten: if an inner type is already a Union, collect its args
            flat = []
            for t in types:
                origin = getattr(t, "__origin__", None)
                if origin is Union:
                    flat.extend(t.__args__)
                else:
                    flat.append(t)
            # Deduplicate while preserving order
            seen = set()
            unique = []
            for t in flat:
                if t not in seen:
                    seen.add(t)
                    unique.append(t)
            if len(unique) == 1:
                base = unique[0]
            elif len(unique) == 2:
                base = Union[unique[0], unique[1]]  # type: ignore
            elif len(unique) == 3:
                base = Union[unique[0], unique[1], unique[2]]  # type: ignore
            else:
                base = unique[0]  # fallback
        if has_null:
            return Optional[base]  # type: ignore
        return base

    if "$ref" in param_def:
        return dict
    if param_def.get("properties") is not None:
        return dict

    return _json_type_to_python(param_def.get("type", "string"))

def _json_type_to_python(json_type: Any) -> Any:
    """Convert JSON Schema type to Python type annotation."""
    if isinstance(json_type, list):
        # Handle union types like ["number", "string", "null"]
        non_null = [t for t in json_type if t != "null"]
        has_null = "null" in json_type
        
        if len(non_null) > 1:
            # Multiple non-null types - create Union
            python_types = [_json_type_to_python(t) for t in non_null]
            # Build Union type dynamically
            if len(python_types) == 2:
                union_type = Union[python_types[0], python_types[1]]  # type: ignore
            elif len(python_types) == 3:
                union_type = Union[python_types[0], python_types[1], python_types[2]]  # type: ignore
            else:
                # Fallback: use first type if more than 3 (shouldn't happen in practice)
                union_type = python_types[0]
            
            if has_null:
                return Optional[union_type]  # type: ignore
            return union_type
        elif non_null:
            # Single non-null type, possibly with null
            base_type = _json_type_to_python(non_null[0])
            if has_null:
                return Optional[base_type]  # type: ignore
            return base_type
        else:
            # Only null (shouldn't happen in practice)
            return str
    
    type_map = {
        "string": str,
        "integer": int,
        "number": float,
        "boolean": Union[str, bool],  # Accept strings for boolean coercion (e.g., "true" → True)
        "array": list,
        "object": dict,
    }
    return type_map.get(json_type, str)

def _build_annotated_type(
    base_type: Any,
    is_required: bool,
    description: Optional[str] = None,
    enum_values: Optional[list] = None,
) -> Any:
    """Build an Annotated type that carries schema metadata through to FastMCP/Pydantic.

    Returns Annotated[type, Field(...)] when metadata exists, plain type otherwise.
    """
    field_kwargs: dict[str, Any] = {}
    if description:
        field_kwargs["description"] = description
    if enum_values:
        field_kwargs["json_schema_extra"] = {"enum": enum_values}

    if not field_kwargs:
        return Optional[base_type] if not is_required else base_type

    if is_required:
        return Annotated[base_type, Field(**field_kwargs)]
    else:
        return Annotated[Optional[base_type], Field(default=None, **field_kwargs)]

def _handler_arguments(tool_name: str, kwargs: dict) -> dict:
    # FastMCP fills omitted declared options with None. Review selectors are
    # extras, so a present null is explicit and must reach the write guard.
    return {
        k: v for k, v in kwargs.items()
        if v is not None or (tool_name == "request_review" and k in ("action", "op"))
    }


def _create_simple_wrapper(
    tool_name: str,
    param_info: list,
    get_handler: Callable,
) -> Callable:
    """Create wrapper for tools that don't need session injection.

    Args:
        tool_name: Name of the tool
        param_info: List of (name, type, is_required, description, enum_values) tuples
        get_handler: Function that returns the actual handler (e.g., get_tool_wrapper)
    """
    declared = tuple(name for name, *_ in param_info)

    # Build proper signature with typed parameters, preserving schema metadata
    params = []
    for name, ptype, is_required, description, enum_values in param_info:
        annotated_type = _build_annotated_type(ptype, is_required, description, enum_values)
        if is_required:
            param = inspect.Parameter(
                name,
                inspect.Parameter.KEYWORD_ONLY,
                annotation=annotated_type,
            )
        else:
            param = inspect.Parameter(
                name,
                inspect.Parameter.KEYWORD_ONLY,
                default=None,
                annotation=annotated_type,
            )
        params.append(param)
    
    # Create and set the signature
    sig = inspect.Signature(params, return_annotation=dict)
    
    # The actual implementation collects kwargs
    async def typed_wrapper(**kwargs) -> dict:
        # Names the argument model dropped (enable_extra_argument_passthrough).
        dropped = kwargs.pop(DROPPED_ARGUMENTS_KEY, None)
        # Handle CLI's kwargs wrapping: {"kwargs": {"name": "..."}} -> {"name": "..."}
        if "kwargs" in kwargs:
            wrapped = kwargs.pop("kwargs")
            if isinstance(wrapped, str):
                import json
                try:
                    wrapped = json.loads(wrapped)
                except json.JSONDecodeError:
                    pass
            if isinstance(wrapped, dict):
                kwargs.update(wrapped)

        # A copy carried inside a ``kwargs`` wrapper is the caller's, not the
        # argument model's: discard it.
        kwargs.pop(DROPPED_ARGUMENTS_KEY, None)

        # Filter out None values for cleaner handler calls
        filtered = _handler_arguments(tool_name, kwargs)
        handler = get_handler(tool_name)
        result = await handler(**filtered)
        return attach_unknown_parameters(
            result, unknown_parameters_notice(tool_name, dropped, declared)
        )

    typed_wrapper.__signature__ = sig
    typed_wrapper.__name__ = tool_name
    typed_wrapper.__qualname__ = tool_name

    return typed_wrapper

def _create_session_wrapper(
    tool_name: str,
    param_info: list,
    get_handler: Callable,
    session_extractor: Callable,
) -> Callable:
    """Create wrapper for tools that need session injection.

    Args:
        tool_name: Name of the tool
        param_info: List of (name, type, is_required, description, enum_values) tuples
        get_handler: Function that returns the actual handler (e.g., get_tool_wrapper)
        session_extractor: Function to extract session_id from context (ctx -> str)
    """
    from src.mcp_compat import Context

    declared = tuple(name for name, *_ in param_info)

    # Build signature: ctx first, then typed params
    params = [
        inspect.Parameter(
            "ctx",
            inspect.Parameter.KEYWORD_ONLY,
            default=None,
            annotation=Optional[Context],
        )
    ]

    for name, ptype, is_required, description, enum_values in param_info:
        annotated_type = _build_annotated_type(ptype, is_required, description, enum_values)
        if is_required:
            param = inspect.Parameter(
                name,
                inspect.Parameter.KEYWORD_ONLY,
                annotation=annotated_type,
            )
        else:
            param = inspect.Parameter(
                name,
                inspect.Parameter.KEYWORD_ONLY,
                default=None,
                annotation=annotated_type,
            )
        params.append(param)
    
    sig = inspect.Signature(params, return_annotation=dict)
    
    async def typed_wrapper(*, ctx=None, **kwargs) -> dict:
        # Names the argument model dropped (enable_extra_argument_passthrough).
        dropped = kwargs.pop(DROPPED_ARGUMENTS_KEY, None)
        # Handle CLI's kwargs wrapping: {"kwargs": {"name": "..."}} -> {"name": "..."}
        if "kwargs" in kwargs:
            wrapped = kwargs.pop("kwargs")
            if isinstance(wrapped, str):
                import json
                try:
                    wrapped = json.loads(wrapped)
                except json.JSONDecodeError:
                    pass
            if isinstance(wrapped, dict):
                kwargs.update(wrapped)

        # Reset the injection flag per-call (self-healing; cannot leak True from
        # a prior call on a reused context and falsely refuse a real caller).
        try:
            from src.mcp_handlers.context import set_csid_transport_injected
            set_csid_transport_injected(False)
        except Exception:
            pass
        # Inject session if available and not already provided.
        #
        # UNREACHABLE on a direct /mcp/ call for any tool whose schema declares
        # client_session_id (every session-injected tool and alias does).
        # FastMCP validates the arguments before this wrapper runs and hands it
        # every declared parameter, None-filled when the caller omitted it
        # (mcp 2.x `func_metadata.ArgModelBase.model_dump_one_level`), so the
        # key is always present here; the filter below then drops the None.
        # An omitted id therefore reaches dispatch absent, and derive_session_key
        # resolves the call from transport signals (steps 3-7): a client-sent
        # Mcp-Session-Id, an X-Session-ID header and an X-Client-Id header are
        # caller_asserted; an OAuth client id, the IP/UA fingerprint and an
        # onboard pin are server_inferred.
        # Only direct wrapper calls (tests) reach an injection. The nested
        # use_tool path (tool_registration._invoke_mcp_nested_tool) enters the
        # target through get_tool_wrapper, not this wrapper, and injects
        # nothing, so a target named through use_tool resolves its session as
        # it does named directly. Do not "repair" this by testing the value
        # instead of the key: that would copy an X-Session-ID header into
        # arguments flagged transport-injected, downgrading header callers'
        # writes to server_inferred, which STRICT_IDENTITY_REQUIRED refuses.
        # Pinned by tests/test_mcp_x_session_id_read_parity.py and
        # tests/test_use_tool_session_parity.py.
        if session_extractor and ctx:
            session_id = session_extractor(ctx)
            if session_id and "client_session_id" not in kwargs:
                kwargs["client_session_id"] = session_id
                logger.debug(f"[TYPED_WRAPPER] {tool_name}: injected session_id={session_id}")
                # Transport-injected, not caller-sent — mark so resolution does
                # not treat it as caller-proven.
                try:
                    set_csid_transport_injected(True)
                except Exception:
                    pass

        # A copy carried inside a ``kwargs`` wrapper is the caller's, not the
        # argument model's: discard it.
        kwargs.pop(DROPPED_ARGUMENTS_KEY, None)

        # Filter out None values
        filtered = _handler_arguments(tool_name, kwargs)
        handler = get_handler(tool_name)
        result = await handler(**filtered)
        return attach_unknown_parameters(
            result, unknown_parameters_notice(tool_name, dropped, declared)
        )

    typed_wrapper.__signature__ = sig
    typed_wrapper.__name__ = tool_name
    typed_wrapper.__qualname__ = tool_name
    # Sync __annotations__ with the synthesized signature. FastMCP's
    # find_context_parameter reads typing.get_type_hints (which walks
    # __annotations__, not __signature__) to decide whether to skip ctx
    # from the emitted tools/list inputSchema. Without this sync, ctx
    # leaks into the schema as a first-class argument even though the
    # signature annotation correctly types it as Optional[Context].
    typed_wrapper.__annotations__ = {
        p.name: p.annotation
        for p in sig.parameters.values()
        if p.annotation is not inspect.Parameter.empty
    }
    typed_wrapper.__annotations__["return"] = dict

    return typed_wrapper
