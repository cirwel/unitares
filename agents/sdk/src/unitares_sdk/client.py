"""Async governance client — typed MCP tool calls with session management."""

from __future__ import annotations

import asyncio

import anyio
import json
import logging
import os
import time
import urllib.request
import warnings
from typing import Any
from urllib.parse import urlsplit

from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import PaginatedRequestParams

from unitares_sdk._checkin_fields import parse_checkin_result
from unitares_sdk._metrics_fields import resolve_metrics_fields
from unitares_sdk._mcp_httpx import mcp_httpx
from unitares_sdk.errors import (
    GovernanceConnectionError,
    GovernanceToolRefused,
    GovernanceTimeoutError,
    GovernanceUnavailableError,
    IdentityDriftError,
    extract_identity_refusal,
    extract_retry_after_seconds,
    parse_retry_after_header,
)
from unitares_sdk.models import (
    _host_ids_list,
    ArchiveResult,
    AuditResult,
    CheckinRecorded,
    CheckinReplay,
    CheckinResult,
    CleanupResult,
    ConsultResult,
    DelegatedInferenceResult,
    IdentityResult,
    InferenceHostResult,
    InferenceHostsResult,
    MetricsResult,
    ModelResult,
    NoteResult,
    OnboardResult,
    RecoveryResult,
    SearchResult,
)

logger = logging.getLogger(__name__)

# Outer bound for consult, past the server's 480s CONSULT_TIMEOUT_S. It does
# not raise the HTTP client's own timeout; see consult()'s docstring.
_CONSULT_CLIENT_TIMEOUT_S = 495.0


def _warn_call_model_deprecated() -> None:
    warnings.warn(
        "call_model() is deprecated since 2026-10-16; use consult(brief=..., "
        "effort='standard'). call_model() remains for model, temperature or "
        "max_tokens on an HTTP host.",
        DeprecationWarning,
        stacklevel=3,
    )

# Connect-handshake failures worth retrying: timeout (incl. the bounded
# initialize()) and connection-level transients. Auth/protocol errors are NOT
# here — they are deterministic and must surface immediately, not burn retries.
# asyncio.wait_for raises asyncio.TimeoutError (== builtin TimeoutError on 3.11+).
# The httpx entries must come from the library the installed mcp transport
# uses (httpx2 on mcp 2.x): the exception classes are distinct types per
# library, so a tuple built from the wrong one silently stops matching and
# every transient becomes a hard connect failure.
_httpx = mcp_httpx()
_CONNECT_RETRYABLE = (
    asyncio.TimeoutError,
    _httpx.ConnectError,
    _httpx.ConnectTimeout,
    _httpx.ReadTimeout,
    _httpx.RemoteProtocolError,
    ConnectionError,
)

# Tools that must NOT get automatic session injection
_IDENTITY_TOOLS = frozenset({"onboard", "identity"})



def _raise_if_guidance(tool: str, raw: object) -> None:
    """Turn a guidance reply into a readable error before model validation.

    Governance answers some identity calls with ``success: true`` and a
    ``status`` describing what it wants instead -- no uuid, no
    client_session_id. Those fields are required by the response models, so
    validation failed with a pydantic "field required" error and the server's
    hint / next_step / safe_options were lost. Checked here, ahead of
    model_validate, so the caller gets the guidance rather than a schema
    complaint.

    Only a payload that is BOTH missing an identity and carrying a status is
    treated as guidance; a normal response with an unfamiliar extra status must
    still validate.
    """
    if not isinstance(raw, dict):
        return
    if raw.get("agent_uuid") or raw.get("uuid") or raw.get("client_session_id"):
        return
    if not raw.get("status"):
        return
    from .errors import IdentityGuidanceReturned
    raise IdentityGuidanceReturned(tool, raw)

class GovernanceClient:
    """Async client for UNITARES governance MCP server.

    Opens a fresh MCP connection per connect()/disconnect() cycle.
    Use as a context manager for convenience::

        async with GovernanceClient() as client:
            result = await client.onboard("MyAgent", force_new=True)
            await client.checkin("did some work")
    """

    def __init__(
        self,
        mcp_url: str = "http://127.0.0.1:8767/mcp/",
        timeout: float = 30.0,
        retry_delay: float = 3.0,
        uds_path: str | None = None,
        connect_timeout: float | None = None,
        connect_retries: int | None = None,
        bearer_token: str | None = None,
    ):
        # S19 substrate-anchored residents (Vigil, Sentinel, Chronicler)
        # connect over Unix-domain socket so the kernel attests their PID
        # to the governance MCP. Set ``uds_path`` explicitly OR set the
        # ``UNITARES_UDS_SOCKET`` env var (the launchd plist is the
        # documented place to set it). Passing ``uds_path`` overrides the
        # env var so tests can pin a value without polluting the
        # environment.
        if uds_path is None:
            uds_path = os.environ.get("UNITARES_UDS_SOCKET") or None

        # Bearer for a server whose /mcp gate is configured
        # (UNITARES_MCP_BEARER_TOKENS). Unset -> no header, so a client
        # against an ungated server is byte-identical to before: this is
        # additive, and turning the gate ON is the operator's separate act.
        # Sent on the UDS transport too — that listener serves the same ASGI
        # app, so the gate applies there as well; kernel PID attestation
        # answers WHO, not WHETHER.
        if bearer_token is None:
            bearer_token = os.environ.get("UNITARES_MCP_BEARER_TOKEN") or None
        self.bearer_token = bearer_token

        self.mcp_url = mcp_url
        self.timeout = timeout
        self.retry_delay = retry_delay
        self.uds_path = uds_path

        # Connect-handshake resilience. The MCP `initialize()` handshake was
        # historically unbounded — under the anyio-asyncio connect tax it can
        # hang on the stream `receive()`, which is NOT covered by httpx's
        # `timeout` (that bounds HTTP reads, not the MCP session's internal
        # anyio stream). An unbounded hang silently consumes the caller's whole
        # cycle budget (Vigil cron 2026-06-02: every check skipped that cycle).
        # We bound `initialize()` with `connect_timeout` and retry the cold
        # connect `connect_retries` times — sized so worst case
        # (connect_timeout * (retries+1) + retry_delay * retries) fits the
        # tightest resident cycle budget (Sentinel = 45s). Env-overridable.
        if connect_timeout is None:
            connect_timeout = float(os.environ.get("UNITARES_CONNECT_TIMEOUT", "10"))
        if connect_retries is None:
            connect_retries = int(os.environ.get("UNITARES_CONNECT_RETRIES", "1"))
        self.connect_timeout = connect_timeout
        self.connect_retries = connect_retries

        # Session state — updated after identity/onboard responses
        self.client_session_id: str | None = None
        self.continuity_token: str | None = None
        self.agent_uuid: str | None = None
        # RFC §7.13: resident name captured on onboard so post-checkin
        # substrate emission can build surface_id = "resident:/<name>".
        # Stays None for non-resident callers; substrate emission skips
        # silently in that case.
        self.resident_name: str | None = None
        # Set by onboard() from the server's mint response; None on servers
        # predating the field, or when no name was supplied.
        self.last_resident_registration: dict | None = None
        # Cached lease handle for substrate emission. Per-client-instance
        # so concurrent residents don't share state.
        from unitares_sdk._substrate import _LeaseCache
        self._substrate_lease_cache = _LeaseCache()

        # MCP transport state
        self._session: ClientSession | None = None
        self._advertised_tools: set[str] = set()
        self._http_client: Any | None = None  # _httpx.AsyncClient
        self._routes_direct: bool | None = None  # cached by _http_routes_direct()
        self._cm_stack: list = []

    # --- Connection lifecycle ---

    async def connect(self) -> None:
        """Open MCP transport with a bounded, retried handshake.

        On each attempt, if any step fails (e.g. httpx.ConnectError, or a
        ``TimeoutError`` from the bounded ``initialize()``), ``disconnect()``
        unwinds whatever was already entered before retry/re-raise. Python does
        NOT call __aexit__ when __aenter__ raises, so without this cleanup the
        MCP streamable_http_client's anyio task group is leaked and later
        unwound on a different task at GC — producing the "Attempted to exit
        cancel scope in a different task than it was entered in" crash that
        killed the sentinel repeatedly (KG 2026-04-19T00:51:46).

        Transient failures (timeout/connection-level) are retried up to
        ``connect_retries`` times; non-transient ones (auth, protocol) surface
        immediately without burning the retry budget. See __init__ for why the
        handshake is bounded (an unbounded ``initialize()`` hang is invisible
        to httpx's timeout and silently consumes the caller's cycle budget).
        """
        attempts = self.connect_retries + 1
        for attempt in range(1, attempts + 1):
            try:
                await self._open_session()
                return
            except _CONNECT_RETRYABLE as e:
                await self.disconnect()  # unwind partial state before retrying
                if attempt < attempts:
                    logger.warning(
                        "connect() attempt %d/%d failed (%s: %s); retrying in %.1fs",
                        attempt, attempts, type(e).__name__, e, self.retry_delay,
                    )
                    await asyncio.sleep(self.retry_delay)
                    continue
                logger.warning(
                    "connect() failed after %d attempt(s) (%s: %s); giving up",
                    attempts, type(e).__name__, e,
                )
                raise
            except BaseException as e:
                # Non-transient (auth, protocol) AND cancellation: unwind and
                # surface at once. Catching BaseException is deliberate — a
                # CancelledError from the caller's outer cycle timeout would
                # otherwise skip disconnect() entirely (it is not in
                # _CONNECT_RETRYABLE), leaking the partially-entered anyio task
                # group. disconnect() shields its own unwind, so cleanup
                # completes before the CancelledError propagates.
                logger.warning(
                    "connect() failed (%s: %s); unwinding partial state",
                    type(e).__name__, e,
                )
                await self.disconnect()
                raise

    async def _open_session(self) -> None:
        """Open transport + session and run the bounded MCP initialize handshake.

        Factored out of connect() so the retry loop can re-enter cleanly and so
        the bounded-initialize behavior is unit-testable. Raises on any failure;
        connect() owns unwind/retry. Never swallows — a partially-opened stack
        is left for connect()'s disconnect() to unwind.
        """
        # S19: when uds_path is set, route the underlying HTTP requests over
        # a Unix-domain socket via AsyncHTTPTransport(uds=...). The MCP
        # client still speaks HTTP semantically; only the network boundary
        # changes. The Host header in mcp_url is informational under UDS
        # (the kernel resolves the connection via the socket file path).
        # Both classes come from _httpx (the mcp_httpx() seam) so the injected
        # client is the type this mcp's transport calls .sse() on — httpx2
        # carries uds= on AsyncHTTPTransport just as httpx 0.x does, so the
        # UDS boundary is unchanged by the move.
        # One deadline for the probe and the handshake, so an attempt still costs at
        # most connect_timeout (the budget documented in __init__).
        deadline = time.monotonic() + self.connect_timeout
        await self._probe_transport(timeout=self.connect_timeout)
        auth_headers = (
            {"Authorization": f"Bearer {self.bearer_token}"}
            if self.bearer_token
            else {}
        )
        if self.uds_path:
            transport = _httpx.AsyncHTTPTransport(uds=self.uds_path)
            self._http_client = _httpx.AsyncClient(
                http2=False,
                timeout=self.timeout,
                transport=transport,
                headers=auth_headers,
            )
            logger.info(
                "[SDK] connecting via UDS at %s (substrate-attestation transport)",
                self.uds_path,
            )
        else:
            self._http_client = _httpx.AsyncClient(
                http2=False, timeout=self.timeout, headers=auth_headers,
            )

        cm = streamable_http_client(self.mcp_url, http_client=self._http_client)
        # mcp 1.x yields (read, write, get_session_id); 2.x drops the third
        # element, so unpack by index rather than arity.
        streams = await cm.__aenter__()
        read, write = streams[0], streams[1]
        self._cm_stack.append(cm)

        session_cm = ClientSession(read, write)
        self._session = await session_cm.__aenter__()
        self._cm_stack.append(session_cm)

        # Bound the handshake: an anyio-stream hang inside initialize() is not
        # covered by httpx's timeout, so without this it blocks until the
        # caller's outer cycle timeout cancels the whole cycle.
        with anyio.fail_after(max(0.0, deadline - time.monotonic())):
            await self._session.initialize()
            await self._discover_tools()

    async def _probe_transport(self, timeout: float | None = None) -> None:
        """Open and close one plain connection to the server before the MCP handshake.

        Under mcp 2.x a refused connection (no listener, or a missing UDS
        socket file) does not surface as ``httpx.ConnectError``: the
        transport's task group cancels the pending ``initialize()``, so
        connect() sees a ``CancelledError`` within milliseconds and, reading it
        as caller cancellation, never retries. Seen 2026-12-05 when a daily
        job started at login before the governance socket was up. The probe
        turns "nothing is listening" into a ``ConnectionError``, which
        connect() retries. It checks reachability only and sends no request.
        Skipped when httpx would reach the server through a proxy, since a
        direct probe could then fail where httpx succeeds.
        """
        timeout = self.connect_timeout if timeout is None else timeout
        try:
            if self.uds_path:
                target = self.uds_path
                _, writer = await asyncio.wait_for(
                    asyncio.open_unix_connection(self.uds_path), timeout,
                )
            else:
                parts = urlsplit(self.mcp_url)
                host = parts.hostname
                if not host or parts.scheme not in ("http", "https"):
                    return
                port = parts.port or (443 if parts.scheme == "https" else 80)
                target = f"{host}:{port}"
                if not await self._http_routes_direct(parts.scheme):
                    return
                # Happy Eyeballs, as httpx's own connector does: a first address that
                # drops packets must not time the probe out before the next is tried.
                _, writer = await asyncio.wait_for(
                    asyncio.open_connection(host, port, happy_eyeballs_delay=0.25),
                    timeout,
                )
        except TimeoutError as e:
            # TimeoutError subclasses OSError; keep it a timeout (also retryable).
            raise TimeoutError(
                f"governance server at {target} did not accept a connection within {timeout}s"
            ) from e
        except OSError as e:
            raise ConnectionError(f"governance server not reachable at {target}: {e}") from e
        writer.close()
        try:
            await writer.wait_closed()
        except OSError:
            pass

    async def _http_routes_direct(self, scheme: str) -> bool:
        """Whether httpx would connect to ``mcp_url`` directly rather than via a proxy.

        Asks the HTTP library in use, so proxy and NO_PROXY handling (environment,
        and system proxies such as macOS settings) match the real connection
        exactly; urllib reads NO_PROXY entries differently. The answer is cached
        per client. Without that routing hook, any configured proxy for the
        scheme counts as "not direct", which only skips the probe.
        """
        if self._routes_direct is not None:
            return self._routes_direct
        try:
            probe_client = _httpx.AsyncClient(http2=False)
            try:
                transport = probe_client._transport_for_url(_httpx.URL(self.mcp_url))
                direct = transport is probe_client._transport
            finally:
                await probe_client.aclose()
        except Exception:  # noqa: BLE001 - routing hook missing or proxy deps absent
            proxies = urllib.request.getproxies()
            direct = not (proxies.get(scheme) or proxies.get("all"))
        self._routes_direct = direct
        return direct

    async def _discover_tools(self) -> None:
        """Cache the transport catalog so omitted tools use its gateway.

        MCP validates results against the advertised catalog. Calling an
        omitted capability directly works on UNITARES but loses that validation
        and emits a warning on every call. Older/full-catalog servers without
        use_tool keep direct dispatch.
        """
        names: set[str] = set()
        cursor = None
        while True:
            page = await self._session.list_tools(params=PaginatedRequestParams(cursor=cursor))
            names.update(tool.name for tool in page.tools)
            cursor = getattr(page, "next_cursor", getattr(page, "nextCursor", None))
            if not cursor:
                break
        self._advertised_tools = names

    async def disconnect(self) -> None:
        """Close MCP transport, in this task, and leave this task usable.

        connect() entered the transport's and the session's anyio task groups
        in this task, so their cancel scopes must exit here and in reverse
        order. Each ``__aexit__`` therefore runs directly, with no scope of its
        own around it: a ``CancelScope(shield=True)`` wrapper put a newer scope
        on top of the one being exited, anyio left that exit's cancellation
        pending on this task, and the next client in the task died with
        ``CancelledError`` on its first await (every second cycle of
        ``run_forever``; 2026-12-20). The wrapper never stopped a caller's
        timeout either, since anyio shields do not block ``Task.cancel()``.

        Every step still runs when the caller cancels mid-cleanup: a
        cancellation is held until the stack is unwound and then re-raised.
        A step that is skipped leaves the transport's task group to be
        unwound at GC on another task: "exit cancel scope in a different
        task" (the sentinel crash, KG 2026-04-19T00:51:46). anyio's
        ``TaskGroup.__aexit__`` already shields its own wait for children.
        """
        cancelled: BaseException | None = None
        for cm in reversed(self._cm_stack):
            try:
                await cm.__aexit__(None, None, None)
            except asyncio.CancelledError as e:
                cancelled = cancelled or e
            except Exception:
                pass
        self._cm_stack.clear()
        self._session = None
        self._advertised_tools.clear()
        if self._http_client:
            try:
                await self._http_client.aclose()
            except asyncio.CancelledError as e:
                cancelled = cancelled or e
            except Exception:
                pass
            self._http_client = None
        if cancelled is not None:
            raise cancelled

    async def __aenter__(self) -> GovernanceClient:
        await self.connect()
        return self

    async def __aexit__(self, *exc: Any) -> None:
        await self.disconnect()

    # --- Raw tool call ---

    async def call_tool(
        self,
        tool_name: str,
        arguments: dict,
        *,
        timeout: float | None = None,
        retry: bool = True,
    ) -> dict:
        """Call an MCP tool and return the parsed JSON response.

        Handles session injection, timeout, one retry on transient errors,
        and MCP content block parsing. ``retry=False`` makes exactly one
        attempt, for calls that must not be sent twice: after a timeout or
        transport error the first may still be running server-side.
        """
        if self._session is None:
            raise GovernanceConnectionError("Not connected — call connect() first")

        effective_timeout = timeout or self.timeout
        injected_args = self._inject_session(tool_name, arguments)
        wire_name, wire_args = tool_name, injected_args
        if "use_tool" in self._advertised_tools and tool_name not in self._advertised_tools:
            wire_name = "use_tool"
            wire_args = self._inject_session("use_tool", {
                "tool_name": tool_name,
                "arguments": injected_args,
            })
        last_error: Exception | None = None

        for attempt in range(2 if retry else 1):
            try:
                with anyio.fail_after(effective_timeout):
                    result = await self._session.call_tool(wire_name, wire_args)
                raw = self._parse_mcp_result(result)
                # Wave 3 §3.2: the cutover proxy / fail-fast writer surfaces a
                # typed-unavailable payload. Honor retry_after_seconds with one
                # retry (prereq PR #10 consumer contract), then raise typed so
                # resident cycle loops can back off with the server's delay.
                retry_after = extract_retry_after_seconds(raw)
                if retry_after is not None:
                    last_error = GovernanceUnavailableError(
                        f"{tool_name}: governance temporarily unavailable "
                        f"(retry_after_seconds={retry_after})",
                        retry_after_seconds=retry_after,
                    )
                    if attempt == 0 and retry:
                        logger.warning(
                            "%s unavailable (503-equivalent), retrying in %.1fs",
                            tool_name, retry_after,
                        )
                        await asyncio.sleep(retry_after)
                        continue
                    raise last_error
                # Centralized failure check. The MCP transport can succeed at
                # the HTTP layer but carry a structured tool failure inside
                # the JSON payload. Without this check, callers like onboard()
                # and identity() would silently extract empty identity fields
                # from a failure response (dogfood pulse 2026-05-03 regression).
                self._raise_for_tool_failure(tool_name, raw)
                return raw

            except TimeoutError:
                last_error = GovernanceTimeoutError(
                    f"{tool_name} timed out after {effective_timeout}s"
                )
                if attempt == 0 and retry:
                    logger.warning("Timeout on %s, retrying in %.1fs", tool_name, self.retry_delay)
                    await asyncio.sleep(self.retry_delay)
                    continue
            except _httpx.HTTPStatusError as e:
                # §3.2 cutover 503 surfacing at the HTTP layer instead of as a
                # parsed tool payload. Honor Retry-After; other statuses keep
                # the pre-existing connection-error treatment.
                status = e.response.status_code if e.response is not None else None
                if status == 503:
                    retry_after = (
                        parse_retry_after_header(
                            e.response.headers.get("Retry-After")
                        )
                        if e.response is not None
                        else None
                    ) or 5.0
                    last_error = GovernanceUnavailableError(
                        f"{tool_name}: HTTP 503 from governance transport "
                        f"(retry_after_seconds={retry_after})",
                        retry_after_seconds=retry_after,
                    )
                    if attempt == 0 and retry:
                        logger.warning(
                            "HTTP 503 on %s, retrying in %.1fs", tool_name, retry_after
                        )
                        await asyncio.sleep(retry_after)
                        continue
                else:
                    last_error = GovernanceConnectionError(str(e))
                    if attempt == 0 and retry:
                        await asyncio.sleep(self.retry_delay)
                        continue
            except (_httpx.ConnectError, _httpx.TimeoutException, ConnectionError, OSError) as e:
                last_error = GovernanceConnectionError(str(e))
                if attempt == 0 and retry:
                    logger.warning(
                        "Transient error on %s, retrying in %.1fs: %s",
                        tool_name, self.retry_delay, e,
                    )
                    await asyncio.sleep(self.retry_delay)
                    continue

        raise last_error  # type: ignore[misc]

    # --- Identity ---

    async def onboard(
        self,
        name: str,
        model_type: str = "resident_agent",
        client_hint: str = "resident",
        force_new: bool = False,
        parent_agent_id: str | None = None,
        spawn_reason: str | None = None,
        *,
        retry: bool = True,
        **kwargs: Any,
    ) -> OnboardResult:
        """Register with governance. Maps to server tool: onboard.

        parent_agent_id/spawn_reason: opt-in lineage tracking. When provided,
        the server persists a parent link in core.identities so spawned agents
        are distinguishable from root agents with otherwise-similar signals.

        Set retry=False for a single attempt. On an ambiguous timeout, stop
        and reconcile with the host/server; do not blindly mint again. This
        option controls transport retries, not a server tool argument.
        """
        args: dict[str, Any] = {
            "name": name,
            "model_type": model_type,
            "client_hint": client_hint,
        }
        if force_new:
            args["force_new"] = True
        if parent_agent_id is not None:
            args["parent_agent_id"] = parent_agent_id
        if spawn_reason is not None:
            args["spawn_reason"] = spawn_reason
        args.update(kwargs)

        # A timed-out force_new may already have minted an identity. Hosts
        # without an idempotent recovery contract can disable retransmission.
        raw = await self.call_tool("onboard", args, retry=retry)
        _raise_if_guidance("onboard", raw)
        self._capture_identity(raw)
        # Kept off the model so callers that never look still get it verbatim;
        # OnboardResult surfaces the same dict as a typed field.
        self.last_resident_registration = (
            raw.get("resident_registration") if isinstance(raw, dict) else None
        )
        # RFC §7.13: capture resident name so subsequent checkins can emit
        # substrate observations to lease_plane.surface_leases. Non-resident
        # names are stored too but substrate emission filters them out.
        self.resident_name = name
        return OnboardResult.model_validate(raw)

    async def identity(
        self,
        name: str | None = None,
        resume: bool = True,
        continuity_token: str | None = None,
        parent_agent_id: str | None = None,
        spawn_reason: str | None = None,
        agent_uuid: str | None = None,
        **kwargs: Any,
    ) -> IdentityResult:
        """Resume or query identity. Maps to server tool: identity.

        agent_uuid: pass a known UUID for direct server-side lookup, with the
        continuity_token that proves it is yours. The server ownership-checks
        a named UUID whether or not resume is set; a bare UUID is refused
        under strict identity.

        parent_agent_id/spawn_reason: applied only when this call results in
        identity creation over REST; /mcp/ drops them from identity, and they
        do not make a no-proof call mint. Declare lineage with onboard().
        Ignored on successful resume.

        Raises IdentityGuidanceReturned when the call proves nothing and the
        server answers without an agent.
        """
        args: dict[str, Any] = {"resume": resume}
        if name is not None:
            args["name"] = name
        if continuity_token is not None:
            args["continuity_token"] = continuity_token
        if parent_agent_id is not None:
            args["parent_agent_id"] = parent_agent_id
        if spawn_reason is not None:
            args["spawn_reason"] = spawn_reason
        if agent_uuid is not None:
            args["agent_uuid"] = agent_uuid
        args.update(kwargs)

        raw = await self.call_tool("identity", args)
        # A call that proves nothing is answered with guidance and no agent
        # under strict identity; surface the server's words, not a schema error.
        _raise_if_guidance("identity", raw)
        self._capture_identity(raw)
        # RFC §7.13: capture resident name from identity() too — substrate-
        # anchored residents (Vigil/Sentinel/Watcher/Chronicler) resume via
        # identity() across restarts and never call onboard(), so without
        # this fixup self.resident_name stayed None and the post-checkin
        # substrate emission silently skipped. Caught 2026-05-04 on the
        # canary multi-resident probe (only Steward had a substrate row
        # because it then ran in-process and skipped this code path).
        # Resolution order: explicit name kwarg → raw response 'label' field
        # if the server includes it → leave None (caller may set explicitly).
        if name:
            self.resident_name = name
        elif isinstance(raw, dict) and raw.get("label"):
            self.resident_name = raw["label"]
        return IdentityResult.model_validate(raw)

    # --- Check-in ---

    async def checkin(
        self,
        response_text: str,
        complexity: float = 0.3,
        confidence: float | None = None,
        response_mode: str = "compact",
        epistemic_class: str | None = None,
        **kwargs: Any,
    ) -> CheckinResult | CheckinReplay | CheckinRecorded:
        """Check in with governance via the advertised ``sync_state`` tool.

        A repeated idempotency key can return a ``CheckinReplay`` with the
        accepted checkpoint and no new verdict.
        A server with no assessor returns ``CheckinRecorded``: the checkpoint,
        and no verdict.

        ``sync_state`` is the promoted agent-facing alias of the raw
        ``process_agent_update`` handler (same dispatch, same response shape;
        see ToolAlias in tool_stability.py). We call the alias deliberately.
        #1292 dropped the raw twin from the lite MCP wire, and #2081 registered
        every handler on ``/mcp/`` again, so a current server accepts both
        names; a lite-mode server between those two changes answers the raw
        name with ``Unknown tool`` on the :8767 ``/mcp/`` surface residents
        use. The alias works on both, so do NOT revert to the raw name.

        ``confidence`` and ``epistemic_class`` both default to ``None`` and are
        omitted from the payload when unset. Both fields fabricate an epistemic
        claim if defaulted: a non-None confidence mints a scored prediction, and
        an absent class is coerced to ``agent_report``. Pass them only when the
        claim is true.
        """
        args: dict[str, Any] = {
            "response_text": response_text,
            "complexity": complexity,
            "response_mode": response_mode,
        }
        # `confidence` is a belief. The server mints a SCORED calibration
        # prediction whenever it is not None, and that prediction feeds
        # calibration_error -> _compute_I, which carries verdict authority.
        # Hardcoded defaults poisoned that curve once already. Omitting the
        # field leaves ctx.confidence None and mints nothing, so a caller that
        # holds no belief must place no bet.
        if confidence is not None:
            args["confidence"] = max(0.0, min(1.0, float(confidence)))
        # An absent epistemic_class is coerced to "agent_report" server-side,
        # so silence reads as a positive claim of agent authorship. Say it.
        if epistemic_class is not None:
            args["epistemic_class"] = epistemic_class
        args.update(kwargs)

        raw = await self.call_tool("sync_state", args)
        self._raise_for_tool_failure("sync_state", raw)

        # #425: a strict-identity refusal comes back as a structured SUCCESS
        # shape (no isError, no "error" key), so _raise_for_tool_failure passes
        # it through. Left undetected, the verdict extraction below defaults to
        # "proceed" and we report a successful check-in while the server
        # recorded NOTHING — the resident goes silently dark (Chronicler
        # 2026-06-14). Detect the refusal marker and fail loud instead.
        refusal = extract_identity_refusal(raw)
        if refusal is not None:
            # Recovery for the resume-binding cliff: a long-cadence resident
            # (e.g. Chronicler, daily) can wake with its PG session binding
            # expired AND the anchor's continuity token stale (1h TTL << 24h
            # cadence). The identity() resume reissues a fresh in-memory token
            # but its agent_uuid passthrough (PATH 0) does not mint a session,
            # so this first check-in resolves to a PATH2_RESUME_MISS and the
            # strict gate refuses it. #513 deliberately keeps the continuity
            # token OFF the happy path (S1-c narrowing); here we re-prove
            # ownership EXPLICITLY by presenting the fresh in-memory token on a
            # single recovery retry, which the server honors via PATH 2.8
            # token-rebind (mints a fresh caller-proven session). The token
            # rides the wire only on this recovery — frequent residents whose
            # session row is still live never reach this branch.
            if self.continuity_token and not args.get("continuity_token"):
                retry_args = dict(args)
                retry_args["continuity_token"] = self.continuity_token
                raw = await self.call_tool("sync_state", retry_args)
                self._raise_for_tool_failure("sync_state", raw)
                # Capture the rebound session so later calls this run ride it
                # without re-presenting the token.
                self._capture_identity(raw)
                refusal = extract_identity_refusal(raw)
            if refusal is not None:
                raise refusal

        result = parse_checkin_result(raw)
        if isinstance(result, (CheckinReplay, CheckinRecorded)):
            return result  # No assessment, so no metrics to pass on.
        metrics = result.metrics

        # RFC §7.13: emit substrate observation to lease_plane.surface_leases
        # alongside the existing process_agent_update path. Failure does NOT
        # fail the checkin — RFC §7.13.4 dual-run-authority assignment makes
        # audit.events authoritative until each resident's individual canary
        # completes (PR 8 env-var gate). Skipped silently for non-resident
        # callers (matched against KNOWN_RESIDENT_NAMES in _substrate.py).
        # The lease-plane client is synchronous (2s timeout); run it in a
        # worker thread so it never blocks this event loop mid-checkin.
        try:
            from unitares_sdk._substrate import emit_substrate_observation
            if self.resident_name and self.agent_uuid and metrics:
                await asyncio.to_thread(
                    emit_substrate_observation,
                    resident_name=self.resident_name,
                    holder_uuid=self.agent_uuid,
                    metrics=metrics,
                    cache=self._substrate_lease_cache,
                )
        except Exception as exc:  # noqa: BLE001 — observational-only by contract
            logger.debug("[SDK] substrate emit failed (observational-only): %r", exc)

        return result

    # --- Knowledge graph ---

    async def leave_note(
        self,
        summary: str,
        tags: list[str] | None = None,
        **kwargs: Any,
    ) -> NoteResult:
        """Leave a knowledge graph note. Routes through `knowledge(action='note')`.

        The `leave_note` MCP tool is NOT deprecated (operator decision,
        2026-08-29) — it is a supported low-friction entry point sharing this
        implementation. This method calls `knowledge` directly rather than the
        `leave_note` tool simply because it already had that wiring; both reach
        the same handler and produce the same audit shape and DB row.
        """
        args: dict[str, Any] = {"action": "note", "summary": summary}
        if tags is not None:
            args["tags"] = tags
        args.update(kwargs)
        raw = await self.call_tool("knowledge", args)
        return NoteResult.model_validate(raw)

    async def search_knowledge(self, query: str, **kwargs: Any) -> SearchResult:
        """Search knowledge graph. Maps to server tool: knowledge(action=search)."""
        args: dict[str, Any] = {"action": "search", "query": query}
        args.update(kwargs)
        raw = await self.call_tool("knowledge", args)
        self._raise_for_tool_failure("knowledge", raw)
        return SearchResult.model_validate(raw)

    async def store_discovery(
        self,
        summary: str,
        discovery_type: str,
        severity: str,
        tags: list[str] | None = None,
        details: str | None = None,
        **kwargs: Any,
    ) -> NoteResult:
        """Store a discovery. Maps to server tool: knowledge(action=store)."""
        args: dict[str, Any] = {
            "action": "store",
            "discovery_type": discovery_type,
            "severity": severity,
            "summary": summary,
        }
        if tags is not None:
            args["tags"] = tags
        if details is not None:
            args["details"] = details
        args.update(kwargs)
        raw = await self.call_tool("knowledge", args)
        return NoteResult.model_validate(raw)

    async def audit_knowledge(
        self, scope: str = "open", top_n: int = 10, use_model: bool = False,
        **kwargs: Any
    ) -> AuditResult:
        """Audit knowledge graph. Maps to server tool: knowledge(action=audit).

        ``use_model`` routes the audit through the local LLM to write a prose
        KEEP/ARCHIVE assessment of the stale entries. It is off by default
        because it costs a model round-trip and nothing in this tree reads the
        field it produces: ``model_assessment`` is written by
        ``knowledge_graph_lifecycle.py`` and has no caller. Pass
        ``use_model=True`` to get it back; the server's own default is also
        off, so omitting the flag and passing False are equivalent.

        Measured 2026-09-08 against the live server, scope=open over 477
        entries: 0.1s without it. With it, four consecutive runs took 11.3s,
        12.1s, 15.8s and 14.9s on an otherwise idle model slot — straddling
        the 15s ceiling that two of Vigil's three audit call sites impose. On
        a slot shared with the Watcher it is slower again. This is a measured
        expense removed, not a proof that every past timeout had this one
        cause; cold model loads and prompt size vary the same number.
        """
        args: dict[str, Any] = {
            "action": "audit",
            "scope": scope,
            "top_n": str(top_n),
        }
        # Sent only when opting IN, so a caller can still defer to whatever the
        # server's default is rather than pinning it from the client side.
        if use_model:
            args["use_model"] = "true"
        args.update(kwargs)
        raw = await self.call_tool("knowledge", args)
        return AuditResult.model_validate(raw)

    async def cleanup_knowledge(
        self, dry_run: bool = False, **kwargs: Any
    ) -> CleanupResult:
        """Clean up knowledge graph. Maps to server tool: knowledge(action=cleanup)."""
        args: dict[str, Any] = {"action": "cleanup", "dry_run": str(dry_run).lower()}
        args.update(kwargs)
        raw = await self.call_tool("knowledge", args)
        return CleanupResult.model_validate(raw)

    # --- Lifecycle ---

    async def archive_orphan_agents(self, **kwargs: Any) -> ArchiveResult:
        """Preview orphan archival candidates. Maps to archive_orphan_agents."""
        raw = await self.call_tool("archive_orphan_agents", kwargs)
        return ArchiveResult.model_validate(raw)

    async def self_recovery(
        self, action: str = "quick", **kwargs: Any
    ) -> RecoveryResult:
        """Trigger self-recovery. Maps to server tool: self_recovery."""
        args: dict[str, Any] = {"action": action}
        args.update(kwargs)
        raw = await self.call_tool("self_recovery", args)
        return RecoveryResult.model_validate(raw)

    # --- Metrics ---

    async def get_metrics(self, **kwargs: Any) -> MetricsResult:
        """Get governance metrics via the advertised ``check_working_state`` alias.

        Same handler as raw ``get_governance_metrics`` (ToolAlias in
        tool_stability.py). A current server accepts the raw name on ``/mcp/``
        (#2081), but a lite-mode server between #1292 and #2081 answers it with
        ``Unknown tool`` on :8767 ``/mcp/``; the alias works on both.

        Defaults ``verbosity="standard"`` when neither ``verbosity`` nor
        ``lite`` is passed, so ``raw_governance`` carries the EISV/coherence
        reading even if a server's ``minimal`` envelope omits estimator fields;
        any explicit ``verbosity`` or ``lite`` in ``kwargs`` is preserved.
        """
        args: dict[str, Any] = dict(kwargs)
        if "verbosity" not in args and "lite" not in args:
            args["verbosity"] = "standard"
        raw = await self.call_tool("check_working_state", args)
        return MetricsResult.model_validate({**raw, **resolve_metrics_fields(raw)})

    # --- Model inference ---

    async def list_inference_hosts(
        self,
        include_unconfigured: bool = False,
        provider_kind: str | None = None,
        **kwargs: Any,
    ) -> InferenceHostsResult:
        """List configured hosts; pass include_unconfigured=True for the full inventory."""
        args: dict[str, Any] = {"include_unconfigured": include_unconfigured}
        if provider_kind is not None:
            args["provider_kind"] = provider_kind
        args.update(kwargs)
        raw = await self.call_tool("list_inference_hosts", args)
        return InferenceHostsResult.model_validate(raw)

    async def describe_inference_host(
        self,
        host_id: str,
        **kwargs: Any,
    ) -> InferenceHostResult:
        """Describe one inference host. Maps to server tool: describe_inference_host."""
        args: dict[str, Any] = {"host_id": host_id}
        args.update(kwargs)
        raw = await self.call_tool("describe_inference_host", args)
        return InferenceHostResult.model_validate(raw)

    async def consult(
        self,
        brief: str,
        purpose: str = "answer",
        effort: str | None = None,
        privacy: str = "local",
        host_id: str | None = None,
        allow_degraded: bool = False,
        response_mode: str = "compact",
        host_ids: list[str] | None = None,
        project_dir: str | None = None,
        **kwargs: Any,
    ) -> ConsultResult:
        """Ask a model for advice. Maps to server tool: consult.

        Advisory only, never an on-record verdict (use request_review for
        that). ``effort`` left as None lets the server infer it from
        ``host_id`` (standard when none is pinned). ``host_ids`` asks
        2 or 3 CLI hosts in parallel (needs
        privacy="cloud_allowed"); their answers are in ``members``. ``project_dir`` lets the
        claude and codex hosts read one operator-listed project. The server forbids
        unknown arguments, so extra kwargs are passed through as given and
        rejected by the server if it does not know them.

        A refusal (``success`` false) raises GovernanceToolRefused, as for
        every SDK call. The call is sent once and never retried. On the MCP
        transport the HTTP client's own ``timeout`` (30s by default) still
        bounds it, so construct the client with a larger ``timeout`` for a
        long consultation (thorough effort can take minutes).
        """
        args: dict[str, Any] = {
            "brief": brief,
            "purpose": purpose,
            "privacy": privacy,
            "allow_degraded": allow_degraded,
            "response_mode": response_mode,
        }
        if effort is not None:
            args["effort"] = effort
        if host_id is not None:
            args["host_id"] = host_id
        if host_ids is not None:
            # Always send a list: /mcp/ refuses a bare string before the
            # server can read it as one host.
            args["host_ids"] = _host_ids_list(host_ids)
        if project_dir is not None:
            args["project_dir"] = project_dir
        args.update(kwargs)
        raw = await self.call_tool(
            "consult",
            args,
            # Never retried: after a timeout the first consultation may still
            # be running, and a second send spends inference twice.
            retry=False,
            timeout=_CONSULT_CLIENT_TIMEOUT_S,
        )
        return ConsultResult.model_validate(raw)

    async def call_model(
        self,
        prompt: str,
        provider: str | None = None,
        model: str | None = None,
        host_id: str | None = None,
        max_tokens: int = 1024,
        temperature: float = 0.0,
        **kwargs: Any,
    ) -> ModelResult:
        """Call a model via governance. Maps to server tool: call_model.

        Deprecated since 2026-10-16, like the server tool: use consult().
        Still the only way to set model, temperature or max_tokens on an
        HTTP host.
        """
        _warn_call_model_deprecated()
        args: dict[str, Any] = {
            "prompt": prompt,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if provider is not None:
            args["provider"] = provider
        if model is not None:
            args["model"] = model
        if host_id is not None:
            args["host_id"] = host_id
        args.update(kwargs)
        raw = await self.call_tool("call_model", args)
        return ModelResult.model_validate(raw)

    async def delegate_inference(
        self,
        prompt: str,
        host_id: str | None = None,
        model: str | None = None,
        task_type: str = "reasoning",
        timeout_s: int = 240,
        **kwargs: Any,
    ) -> DelegatedInferenceResult:
        """Delegate to a strong host model. Maps to delegate_inference.

        Omitted host selection is left to the deployment configuration.
        Sent once and never retried. On the MCP transport the HTTP client's
        own ``timeout`` (30s by default) bounds the call, so construct the
        client with a ``timeout`` above ``timeout_s`` for long delegations.
        """
        args: dict[str, Any] = {
            "prompt": prompt,
            "task_type": task_type,
            "timeout_s": timeout_s,
        }
        if host_id is not None:
            args["host_id"] = host_id
        if model is not None:
            args["model"] = model
        args.update(kwargs)
        raw = await self.call_tool(
            "delegate_inference",
            args,
            # Never retried: after a timeout or transport error the delegated
            # child may still be running, and a second send spawns another.
            # The outer bound stays past the server's await + spawn/backstop
            # budget; on the MCP transport the HTTP client's own timeout
            # still applies (see consult()).
            retry=False,
            timeout=float(timeout_s + 75),
        )
        return DelegatedInferenceResult.model_validate(raw)

    # --- Internal helpers ---

    def _inject_session(self, tool_name: str, arguments: dict) -> dict:
        """Auto-append in-process session ID. Skip for identity tools."""
        if tool_name in _IDENTITY_TOOLS:
            return arguments
        args = dict(arguments)
        if self.client_session_id and "client_session_id" not in args:
            args["client_session_id"] = self.client_session_id
        return args

    def _capture_identity(self, raw: dict) -> None:
        """Extract and store session ID, continuity token, and UUID from a response.

        Skips extraction when the response declares failure — extracted
        fields would be None and would silently overwrite nothing while
        hiding the upstream error. call_tool() already raises in that case;
        this is a defensive guard for callers that pass arbitrary dicts.
        """
        if raw.get("success") is False:
            return

        sid = self._extract_session_id(raw)
        token = self._extract_continuity_token(raw)
        uuid = self._extract_uuid(raw)

        if uuid:
            if self.agent_uuid and uuid != self.agent_uuid:
                raise IdentityDriftError(self.agent_uuid, uuid)
            self.agent_uuid = uuid

        if sid:
            self.client_session_id = sid
        if token:
            self.continuity_token = token

    @staticmethod
    def _extract_session_id(raw: dict) -> str | None:
        return (
            raw.get("client_session_id")
            or raw.get("session_continuity", {}).get("client_session_id")
            or raw.get("identity_summary", {}).get("client_session_id", {}).get("value")
        )

    @staticmethod
    def _extract_continuity_token(raw: dict) -> str | None:
        return (
            raw.get("continuity_token")
            or raw.get("session_continuity", {}).get("continuity_token")
            or raw.get("identity_summary", {}).get("continuity_token", {}).get("value")
            or raw.get("quick_reference", {}).get("for_path0_ownership_proof")
            or raw.get("quick_reference", {}).get("for_strong_resume")
        )

    @staticmethod
    def _extract_uuid(raw: dict) -> str | None:
        return (
            raw.get("uuid")
            or raw.get("agent_uuid")
            or raw.get("bound_identity", {}).get("uuid")
        )

    @staticmethod
    def _raise_for_tool_failure(tool_name: str, raw: dict) -> None:
        if raw.get("success") is False:
            error = raw.get("error", "Unknown error")
            raise GovernanceToolRefused(
                f"Tool {tool_name} failed: {error}",
                error_code=raw.get("error_code"),
                raw=raw,
            )

    @staticmethod
    def _parse_mcp_result(result: Any) -> dict:
        """Parse MCP tool result content blocks into a merged dict.

        Raises GovernanceConnectionError when the MCP layer marked the
        call as an error (result.isError). HTTP-level success does not
        imply tool-level success: the streamable_http transport can wrap
        a structured failure in an otherwise-200 response.
        """
        if getattr(result, "isError", False):
            error_text = ""
            for content in getattr(result, "content", []) or []:
                if hasattr(content, "text"):
                    error_text = content.text
                    break
            raise GovernanceConnectionError(
                f"MCP tool returned isError=true: {error_text or 'no detail'}"
            )

        final: dict = {}
        raw_texts: list[str] = []
        json_parsed = False

        for content in result.content:
            if hasattr(content, "text"):
                text = content.text
                raw_texts.append(text)
                try:
                    data = json.loads(text)
                    if isinstance(data, dict):
                        final.update(data)
                        json_parsed = True
                except json.JSONDecodeError:
                    continue

        if json_parsed:
            return final
        if raw_texts:
            return {"text": "\n".join(raw_texts), "raw": True}
        return {"success": False, "error": "No content in response"}
