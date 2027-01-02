"""Progressive MCP discovery with compact schema annotations.

Every public tool remains registered and dispatchable.  The listing alone is
filtered, and the progressive surface carries ``use_tool`` so schema-driven
clients can discover and invoke capabilities omitted from the initial list.
"""

from __future__ import annotations

import copy
import dataclasses
import inspect
from contextvars import ContextVar, Token
from typing import Any, Iterable, Optional

from src.logging_utils import get_logger
from src.mcp_compat import (
    get_tool_input_schema,
    lowlevel_server,
    set_tool_input_schema,
)
from src.schema_brief import (
    apply_null_default_mode,
    apply_property_title_mode,
    resolve_null_default_mode,
    resolve_property_title_mode,
)

logger = get_logger(__name__)

_request_advertisement_mode: ContextVar[Optional[str]] = ContextVar(
    "unitares_request_advertisement_mode",
    default=None,
)


def set_request_advertisement_mode(mode: Optional[str]) -> Token[Optional[str]]:
    """Set the per-request advertisement mode override ('progressive', 'full', or None)."""
    normalized = mode.strip().lower() if isinstance(mode, str) and mode.strip() else None
    return _request_advertisement_mode.set(normalized)


def reset_request_advertisement_mode(token: Token[Optional[str]]) -> None:
    """Restore the previous per-request advertisement mode override."""
    _request_advertisement_mode.reset(token)


def get_request_advertisement_mode() -> Optional[str]:
    """Return the active per-request advertisement mode override, if any."""
    return _request_advertisement_mode.get()


def effective_tool_mode(mode: Optional[str] = None) -> str:
    """Resolve explicit mode -> request ContextVar -> process TOOL_MODE -> 'full'."""
    from src import tool_modes

    return (mode or get_request_advertisement_mode() or tool_modes.TOOL_MODE or "full").lower()


def advertised_tool_names(mode: Optional[str] = None) -> Optional[set[str]]:
    """Visible names ``tools/list`` may show for this advertisement mode.

    Full mode still needs a concrete allowlist: the mounted FastMCP table can
    contain internal ``hidden=True`` handlers, which are dispatchable by the
    server but must never become part of public discovery.
    """
    resolved = effective_tool_mode(mode)
    from src.interface_contract import get_public_tool_definitions

    surface_mode = "progressive" if resolved == "progressive" else "full"
    names = {tool.name for tool in get_public_tool_definitions(surface_mode)}
    return names


def filter_listed_tools(tools: Iterable[Any], mode: Optional[str] = None) -> list[Any]:
    """Keep the tools ``mode`` advertises, preserving the listing order."""
    listed = list(tools)
    names = advertised_tool_names(mode)
    if names is None:
        return listed
    return [tool for tool in listed if getattr(tool, "name", None) in names]


def apply_listed_schema_policy(tools: Iterable[Any]) -> list[Any]:
    """Apply generated-annotation policy on every advertised listing.

    The registrar hands FastMCP the catalog schema with generated titles and
    null defaults still present (``get_tool_definitions(...="keep")`` in
    ``src/tool_registration.py``), and this is where they come off — per call,
    reading the modes each time, so both
    ``UNITARES_TOOL_SCHEMA_PROPERTY_TITLES=keep`` and
    ``UNITARES_TOOL_SCHEMA_NULL_DEFAULTS=keep`` stay reversible without
    depending on a cached schema built under a previous setting. Only the
    advertised Tool objects are copied; the argument models and dispatch
    validators stay intact. After this step the ``/mcp/`` listing is the
    catalog schema byte for byte
    (tests/test_mcp_schema_parity.py).
    """
    title_mode = resolve_property_title_mode()
    null_default_mode = resolve_null_default_mode()
    result = []
    for tool in tools:
        schema = get_tool_input_schema(tool)
        if (
            schema is None
            or (title_mode == "keep" and null_default_mode == "keep")
        ):
            result.append(tool)
            continue
        advertised = copy.copy(tool)
        schema = apply_property_title_mode(schema, title_mode)
        schema = apply_null_default_mode(schema, null_default_mode)
        set_tool_input_schema(advertised, schema)
        result.append(advertised)
    return result


def _with_instructions(opts: Any, text: str) -> Any:
    if hasattr(opts, "model_copy"):
        return opts.model_copy(update={"instructions": text})
    if dataclasses.is_dataclass(opts):
        return dataclasses.replace(opts, instructions=text)
    opts.instructions = text
    return opts


def mode_filtered_server_class(base: type) -> type:
    """Subclass ``base`` so ``list_tools()`` advertises only the mode's surface.

    Works on both supported mcp majors: 1.x binds ``self.list_tools`` into the
    low-level ``ListToolsRequest`` handler at construction, 2.x routes
    ``on_list_tools`` through ``self.list_tools()``. Overriding the method on a
    subclass covers both; ``call_tool`` is untouched, so every registered name
    still dispatches.
    """

    class ModeFilteredServer(base):  # type: ignore[misc,valid-type]
        def __init__(self, *args: Any, **kwargs: Any):
            super().__init__(*args, **kwargs)
            ll = lowlevel_server(self)
            create_init = getattr(ll, "create_initialization_options", None)
            if ll is None or not callable(create_init):
                return
            from src import tool_modes

            default_instructions = {
                tool_modes.build_server_instructions("progressive"),
                tool_modes.build_server_instructions("full"),
            }
            initial_instructions = getattr(ll, "instructions", None)
            if initial_instructions not in default_instructions:
                return
            try:
                accepts_instructions_kw = (
                    "instructions" in inspect.signature(create_init).parameters
                )
            except (TypeError, ValueError):
                accepts_instructions_kw = False

            def _mode_aware_init_options(*c_args: Any, **c_kwargs: Any) -> Any:
                has_explicit = (
                    "instructions" in c_kwargs
                    and c_kwargs["instructions"] is not None
                )
                explicit_value = None
                if "instructions" in c_kwargs and not accepts_instructions_kw:
                    explicit_value = c_kwargs.pop("instructions")
                opts = create_init(*c_args, **c_kwargs)
                if has_explicit:
                    if explicit_value is not None:
                        return _with_instructions(opts, explicit_value)
                    return opts
                if (
                    get_request_advertisement_mode() is not None
                    and getattr(ll, "instructions", None) == initial_instructions
                ):
                    return _with_instructions(
                        opts,
                        tool_modes.build_server_instructions(effective_tool_mode()),
                    )
                return opts

            ll.create_initialization_options = _mode_aware_init_options

            # MCP 2.x modern Streamable HTTP clients discover server metadata
            # via `server/discover`, which reads `ll.instructions` directly and
            # skips `create_initialization_options()`. Wrap `server/discover`
            # when registered so `/mcp/full/` and `?mode=full|progressive`
            # deliver mode-accurate instructions on both handshake `initialize`
            # and modern `server/discover`.
            request_handlers = getattr(ll, "_request_handlers", None)
            add_handler = getattr(ll, "add_request_handler", None)
            discover_entry = (
                request_handlers.get("server/discover")
                if isinstance(request_handlers, dict)
                else None
            )
            base_discover = getattr(discover_entry, "handler", None)
            discover_params_type = getattr(discover_entry, "params_type", None)
            if (
                callable(base_discover)
                and discover_params_type is not None
                and callable(add_handler)
            ):
                async def _mode_aware_discover(ctx: Any, params: Any) -> Any:
                    result = await base_discover(ctx, params)
                    if (
                        get_request_advertisement_mode() is not None
                        and getattr(ll, "instructions", None) == initial_instructions
                    ):
                        return _with_instructions(
                            result,
                            tool_modes.build_server_instructions(effective_tool_mode()),
                        )
                    return result

                add_handler(
                    "server/discover",
                    discover_params_type,
                    _mode_aware_discover,
                )

        async def list_tools(self, *args: Any, **kwargs: Any):
            listed = await super().list_tools(*args, **kwargs)
            try:
                advertised = apply_listed_schema_policy(filter_listed_tools(listed))
            except Exception as exc:  # pragma: no cover - defensive
                logger.warning(
                    "tools/list mode filter failed; advertising the full "
                    "registered surface: %s",
                    exc,
                )
                advertised = listed
            try:
                from src.checkin_experiment import (
                    apply_listed_tools_wording,
                    warm_experiment_ledger_async,
                )

                await warm_experiment_ledger_async()
                advertised = apply_listed_tools_wording(
                    advertised,
                    surface="mcp_tools_list",
                )
            except Exception as exc:  # pragma: no cover - telemetry never breaks discovery
                logger.debug("tools/list exposure telemetry skipped: %s", exc)
            return advertised

    ModeFilteredServer.__name__ = f"ModeFiltered{base.__name__}"
    ModeFilteredServer.__qualname__ = ModeFilteredServer.__name__
    return ModeFilteredServer
