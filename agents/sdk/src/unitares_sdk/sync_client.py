"""Synchronous governance client — REST or sync-over-async transport."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import urllib.error
import urllib.request
from typing import Any

from unitares_sdk._checkin_fields import parse_checkin_result
from unitares_sdk._metrics_fields import resolve_metrics_fields
from unitares_sdk.errors import (
    GovernanceConnectionError,
    GovernanceTimeoutError,
    GovernanceToolRefused,
    GovernanceUnavailableError,
    IdentityDriftError,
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
    NoteResult,
    OnboardResult,
    RecoveryResult,
    SearchResult,
)

logger = logging.getLogger(__name__)

# Outer bound for consult, past the server's 480s CONSULT_TIMEOUT_S. It does
# not raise the HTTP client's own timeout; see consult()'s docstring.
_CONSULT_CLIENT_TIMEOUT_S = 495.0

def _unwrap_start_session_envelope(raw):
    """start_session answers in the experience envelope: the canonical
    payload rides under raw_governance (full mode) with agent_uuid lifted
    to the top. Return the canonical dict the SDK parsers read."""
    if not isinstance(raw, dict):
        return raw
    inner = raw.get("raw_governance")
    if not isinstance(inner, dict):
        merged = dict(raw)
        if not merged.get("uuid") and raw.get("agent_uuid"):
            merged["uuid"] = raw["agent_uuid"]
        rebind = raw.get("rebind")
        if isinstance(rebind, dict) and not merged.get("continuity_token"):
            if rebind.get("continuity_token"):
                merged["continuity_token"] = rebind["continuity_token"]
        return merged
    merged = dict(inner)
    if not merged.get("uuid") and raw.get("agent_uuid"):
        merged["uuid"] = raw["agent_uuid"]
    if not merged.get("client_session_id") and raw.get("client_session_id"):
        merged["client_session_id"] = raw["client_session_id"]
    rebind = raw.get("rebind")
    if isinstance(rebind, dict) and not merged.get("continuity_token"):
        if rebind.get("continuity_token"):
            merged["continuity_token"] = rebind["continuity_token"]
    return merged



# The call_model() SDK method was removed with the server tool it dispatched
# (deprecated 2026-10-16, pruned in interface contract 4.0.0); use consult().

# Tools that must NOT get automatic session injection
_IDENTITY_TOOLS = frozenset({"start_session", "identity"})


class SyncGovernanceClient:
    """Synchronous client for UNITARES governance.

    Supports two transports:
    - ``transport="rest"`` (default): Uses ``urllib.request`` to POST to
      ``/v1/tools/call``. Safe in any context (no event loop needed).
    - ``transport="mcp"``: Wraps the async ``GovernanceClient`` via
      ``asyncio.run()``. Only safe in standalone processes — raises
      ``RuntimeError`` if a loop is already running.

    Usage::

        client = SyncGovernanceClient(transport="rest")
        result = client.onboard("MyAgent", force_new=True)
        result = client.checkin("did some work")
    """

    def __init__(
        self,
        mcp_url: str = "http://127.0.0.1:8767/mcp/",
        rest_url: str = "http://127.0.0.1:8767/v1/tools/call",
        timeout: float = 30.0,
        transport: str = "rest",
    ):
        self.mcp_url = mcp_url
        self.rest_url = rest_url
        self.timeout = timeout
        self.transport = transport

        # Session state
        self.client_session_id: str | None = None
        self.continuity_token: str | None = None
        self.agent_uuid: str | None = None
        # RFC §7.13: see UnitaresClient docstring. Same shape, sync mirror.
        self.resident_name: str | None = None
        from unitares_sdk._substrate import _LeaseCache
        self._substrate_lease_cache = _LeaseCache()

        # Lazy async client for mcp transport
        self._async_client = None

    def __enter__(self) -> SyncGovernanceClient:
        if self.transport == "mcp":
            self._ensure_async_client()
        return self

    def __exit__(self, *exc: Any) -> None:
        if self._async_client is not None:
            try:
                asyncio.run(self._async_client.disconnect())
            except Exception:
                pass
            self._async_client = None

    # --- Raw tool call ---

    def call_tool(
        self,
        tool_name: str,
        arguments: dict,
        *,
        timeout: float | None = None,
        retry: bool = True,
    ) -> dict:
        """Call a governance tool synchronously.

        ``retry=False`` makes exactly one attempt on either transport: no
        retry after a timeout or transport error (MCP), and none after a 503
        (REST), since a proxy may have forwarded the first request.
        """
        injected_args = self._inject_session(tool_name, arguments)

        if self.transport == "rest":
            result = self._rest_call(
                tool_name, injected_args, timeout=timeout, retry=retry,
            )
        else:
            result = self._mcp_call(
                tool_name, injected_args, timeout=timeout, retry=retry,
            )
        self._raise_for_tool_failure(tool_name, result)
        return result

    # --- Identity ---

    def onboard(
        self,
        name: str,
        model_type: str = "resident_agent",
        client_hint: str = "resident",
        force_new: bool = False,
        **kwargs: Any,
    ) -> OnboardResult:
        args: dict[str, Any] = {
            "name": name,
            "model_type": model_type,
            "client_hint": client_hint,
        }
        if force_new:
            args["force_new"] = True
        args.update(kwargs)
        args.setdefault("response_mode", "full")
        raw = _unwrap_start_session_envelope(self.call_tool("start_session", args))
        self._capture_identity(raw)
        # RFC §7.13: capture resident name for substrate emission (mirrors UnitaresClient).
        self.resident_name = name
        return OnboardResult.model_validate(raw)

    def identity(
        self,
        name: str | None = None,
        resume: bool = True,
        continuity_token: str | None = None,
        **kwargs: Any,
    ) -> IdentityResult:
        args: dict[str, Any] = {"resume": resume}
        if name is not None:
            args["name"] = name
        if continuity_token is not None:
            args["continuity_token"] = continuity_token
        args.update(kwargs)
        raw = self.call_tool("identity", args)
        self._capture_identity(raw)
        # RFC §7.13: capture resident name from identity() too (mirrors UnitaresClient).
        # Substrate-anchored residents resume via identity() across restarts and
        # never call onboard(); without this the post-checkin substrate emission
        # silently skipped because resident_name stayed None.
        if name:
            self.resident_name = name
        elif isinstance(raw, dict) and raw.get("label"):
            self.resident_name = raw["label"]
        return IdentityResult.model_validate(raw)

    # --- Check-in ---

    def checkin(
        self,
        response_text: str,
        complexity: float = 0.3,
        confidence: float | None = None,
        response_mode: str = "compact",
        epistemic_class: str | None = None,
        **kwargs: Any,
    ) -> CheckinResult | CheckinReplay | CheckinRecorded:
        """Sync mirror of :meth:`UnitaresClient.checkin`.

        A repeated idempotency key can return a ``CheckinReplay`` with the
        accepted checkpoint and no new verdict.
        A server with no assessor returns ``CheckinRecorded``: the checkpoint,
        and no verdict.

        ``confidence`` and ``epistemic_class`` default to ``None`` and are
        omitted when unset: a non-None confidence mints a scored calibration
        prediction, and an absent class is coerced to ``agent_report``
        server-side. Defaulting either one fabricates a claim the caller
        never made.
        """
        args: dict[str, Any] = {
            "response_text": response_text,
            "complexity": complexity,
            "response_mode": response_mode,
        }
        if confidence is not None:
            args["confidence"] = max(0.0, min(1.0, float(confidence)))
        if epistemic_class is not None:
            args["epistemic_class"] = epistemic_class
        args.update(kwargs)
        # sync_state: advertised alias of the raw process_agent_update handler.
        # A current server accepts both names on /mcp/ (#2081); a lite-mode server
        # between #1292 and #2081 answers the raw name "Unknown tool". The alias
        # works on both (see client.py).
        raw = self.call_tool("sync_state", args)
        self._raise_for_tool_failure("sync_state", raw)

        result = parse_checkin_result(raw)
        if isinstance(result, (CheckinReplay, CheckinRecorded)):
            return result  # No assessment, so no metrics to pass on.
        metrics = result.metrics

        # RFC §7.13: emit substrate observation alongside process_agent_update
        # (mirrors UnitaresClient.checkin). Failure observational-only.
        try:
            from unitares_sdk._substrate import emit_substrate_observation
            if self.resident_name and self.agent_uuid and metrics:
                emit_substrate_observation(
                    resident_name=self.resident_name,
                    holder_uuid=self.agent_uuid,
                    metrics=metrics,
                    cache=self._substrate_lease_cache,
                )
        except Exception as exc:  # noqa: BLE001 — observational-only by contract
            logger.debug("[SDK] substrate emit failed (observational-only): %r", exc)

        return result

    # --- Knowledge graph ---

    def leave_note(
        self, summary: str, tags: list[str] | None = None, **kwargs: Any
    ) -> NoteResult:
        """Routes through `knowledge(action='note')` — the `leave_note` MCP tool
        is deprecated (issue #429) but the SDK method name is retained for
        backward compatibility.
        """
        args: dict[str, Any] = {"action": "note", "summary": summary}
        if tags is not None:
            args["tags"] = tags
        args.update(kwargs)
        raw = self.call_tool("knowledge", args)
        return NoteResult.model_validate(raw)

    def search_knowledge(self, query: str, **kwargs: Any) -> SearchResult:
        args: dict[str, Any] = {"action": "search", "query": query}
        args.update(kwargs)
        raw = self.call_tool("knowledge", args)
        self._raise_for_tool_failure("knowledge", raw)
        return SearchResult.model_validate(raw)

    def store_discovery(
        self,
        summary: str,
        discovery_type: str,
        severity: str,
        tags: list[str] | None = None,
        details: str | None = None,
        **kwargs: Any,
    ) -> NoteResult:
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
        raw = self.call_tool("knowledge", args)
        return NoteResult.model_validate(raw)

    def audit_knowledge(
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
        raw = self.call_tool("knowledge", args)
        return AuditResult.model_validate(raw)

    def cleanup_knowledge(
        self, dry_run: bool = False, **kwargs: Any
    ) -> CleanupResult:
        args: dict[str, Any] = {"action": "cleanup", "dry_run": str(dry_run).lower()}
        args.update(kwargs)
        raw = self.call_tool("knowledge", args)
        return CleanupResult.model_validate(raw)

    # --- Lifecycle ---

    def archive_orphan_agents(self, **kwargs: Any) -> ArchiveResult:
        """Preview orphan archival candidates. Maps to archive_orphan_agents."""
        raw = self.call_tool("archive_orphan_agents", kwargs)
        return ArchiveResult.model_validate(raw)

    def self_recovery(self, action: str = "quick", **kwargs: Any) -> RecoveryResult:
        args: dict[str, Any] = {"action": action}
        args.update(kwargs)
        raw = self.call_tool("self_recovery", args)
        return RecoveryResult.model_validate(raw)

    # --- Metrics ---

    def get_metrics(self, **kwargs: Any) -> MetricsResult:
        # check_working_state: advertised alias of get_governance_metrics.
        # Defaults verbosity="standard" only when neither verbosity nor lite is
        # given, so explicit verbosity or lite overrides win.
        args: dict[str, Any] = dict(kwargs)
        if "verbosity" not in args and "lite" not in args:
            args["verbosity"] = "standard"
        raw = self.call_tool("check_working_state", args)
        return MetricsResult.model_validate({**raw, **resolve_metrics_fields(raw)})

    # --- Model inference ---

    def list_inference_hosts(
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
        raw = self.call_tool("list_inference_hosts", args)
        return InferenceHostsResult.model_validate(raw)

    def describe_inference_host(
        self,
        host_id: str,
        **kwargs: Any,
    ) -> InferenceHostResult:
        args: dict[str, Any] = {"host_id": host_id}
        args.update(kwargs)
        raw = self.call_tool("describe_inference_host", args)
        return InferenceHostResult.model_validate(raw)

    def consult(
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
        raw = self.call_tool(
            "consult",
            args,
            # Never retried: after a timeout the first consultation may still
            # be running, and a second send spends inference twice.
            retry=False,
            timeout=_CONSULT_CLIENT_TIMEOUT_S,
        )
        return ConsultResult.model_validate(raw)

    def delegate_inference(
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
        raw = self.call_tool(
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

    # --- REST transport ---

    def _rest_call(
        self,
        tool_name: str,
        arguments: dict,
        *,
        timeout: float | None = None,
        retry: bool = True,
    ) -> dict:
        """POST to /v1/tools/call and parse the response envelope.

        Wave 3 §3.2 (prereq PR #10 consumer contract): an HTTP 503 carrying
        the typed-unavailable body is retried once after the server-suggested
        delay (``Retry-After`` header, falling back to the body's
        ``retry_after_seconds``), then surfaced as
        ``GovernanceUnavailableError`` so resident cycle loops can back off
        with the server's delay instead of guessing.
        """
        effective_timeout = timeout or self.timeout
        payload = json.dumps({"name": tool_name, "arguments": arguments}).encode()

        data: dict | None = None
        for attempt in range(2):
            headers = {"Content-Type": "application/json"}
            # Same contract as the async client: present only when configured,
            # so an ungated server sees exactly the request it saw before.
            bearer = os.environ.get("UNITARES_MCP_BEARER_TOKEN") or None
            if bearer:
                headers["Authorization"] = f"Bearer {bearer}"
            req = urllib.request.Request(
                self.rest_url,
                data=payload,
                headers=headers,
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=effective_timeout) as resp:
                    data = json.loads(resp.read().decode())
                break
            except TimeoutError as e:
                raise GovernanceTimeoutError(
                    f"{tool_name} timed out after {effective_timeout}s"
                ) from e
            except urllib.error.HTTPError as e:
                if e.code == 503:
                    retry_after = self._extract_503_retry_after(e)
                    if attempt == 0 and retry:
                        logger.warning(
                            "%s unavailable (HTTP 503), retrying in %.1fs",
                            tool_name, retry_after,
                        )
                        time.sleep(retry_after)
                        continue
                    raise GovernanceUnavailableError(
                        f"{tool_name}: governance temporarily unavailable "
                        f"(retry_after_seconds={retry_after})",
                        retry_after_seconds=retry_after,
                    ) from e
                raise GovernanceConnectionError(
                    f"REST call to {self.rest_url} failed: {e}"
                ) from e
            except urllib.error.URLError as e:
                if isinstance(getattr(e, "reason", None), TimeoutError):
                    raise GovernanceTimeoutError(
                        f"{tool_name} timed out after {effective_timeout}s"
                    ) from e
                raise GovernanceConnectionError(f"REST call to {self.rest_url} failed: {e}") from e
        assert data is not None  # loop either broke with data or raised

        if not data.get("success", False):
            error = data.get("error", "Unknown error")
            raise GovernanceConnectionError(f"Tool {tool_name} failed: {error}")

        result = data.get("result")
        if result is None:
            raise GovernanceConnectionError(f"No result from {tool_name}")

        # Check MCP-level isError flag (outer envelope success doesn't
        # guarantee the tool itself succeeded).
        if isinstance(result, dict) and result.get("isError"):
            content = result.get("content", [])
            error_text = " ".join(
                item["text"]
                for item in content
                if isinstance(item, dict) and "text" in item
            )
            raise GovernanceConnectionError(
                f"Tool {tool_name} returned error: {error_text or 'unknown'}"
            )

        # _build_http_tool_response normalizes most core tools to a plain dict.
        # For single-content-block results, the result may still be a string.
        if isinstance(result, str):
            try:
                return json.loads(result)
            except json.JSONDecodeError:
                return {"text": result, "raw": True}

        if isinstance(result, dict):
            # Multi-content block: {content: [{type, text}, ...]}
            content = result.get("content")
            if content and isinstance(content, list):
                merged: dict = {}
                for item in content:
                    if isinstance(item, dict) and "text" in item:
                        try:
                            parsed = json.loads(item["text"])
                            if isinstance(parsed, dict):
                                merged.update(parsed)
                        except json.JSONDecodeError:
                            pass
                return merged if merged else result
            return result

        raise GovernanceConnectionError(
            f"Unexpected result type from {tool_name}: {type(result)}"
        )

    # --- MCP transport (sync wrapper) ---

    def _ensure_async_client(self) -> None:
        if self._async_client is None:
            try:
                asyncio.get_running_loop()
                raise RuntimeError(
                    "SyncGovernanceClient(transport='mcp') cannot be used inside "
                    "a running event loop. Use transport='rest' or the async "
                    "GovernanceClient instead."
                )
            except RuntimeError as e:
                if "no running event loop" not in str(e).lower():
                    raise
            from unitares_sdk.client import GovernanceClient

            self._async_client = GovernanceClient(
                mcp_url=self.mcp_url, timeout=self.timeout
            )
            asyncio.run(self._async_client.connect())

    def _mcp_call(
        self,
        tool_name: str,
        arguments: dict,
        *,
        timeout: float | None = None,
        retry: bool = True,
    ) -> dict:
        """Route through async client via asyncio.run()."""
        self._ensure_async_client()
        assert self._async_client is not None
        return asyncio.run(
            self._async_client.call_tool(
                tool_name, arguments, timeout=timeout, retry=retry,
            )
        )

    # --- Session helpers (shared with async client) ---

    def _inject_session(self, tool_name: str, arguments: dict) -> dict:
        if tool_name in _IDENTITY_TOOLS:
            return arguments
        args = dict(arguments)
        if self.client_session_id and "client_session_id" not in args:
            args["client_session_id"] = self.client_session_id
        return args

    def _capture_identity(self, raw: dict) -> None:
        # See GovernanceClient._capture_identity for why this short-circuits
        # on declared failure. call_tool() raises in that case, but external
        # callers may pass arbitrary dicts.
        if raw.get("success") is False:
            return

        from unitares_sdk.client import GovernanceClient

        sid = GovernanceClient._extract_session_id(raw)
        token = GovernanceClient._extract_continuity_token(raw)
        uuid = GovernanceClient._extract_uuid(raw)

        if uuid:
            if self.agent_uuid and uuid != self.agent_uuid:
                raise IdentityDriftError(self.agent_uuid, uuid)
            self.agent_uuid = uuid
        if sid:
            self.client_session_id = sid
        if token:
            self.continuity_token = token

    @staticmethod
    def _raise_for_tool_failure(tool_name: str, raw: dict) -> None:
        if raw.get("success") is False:
            error = raw.get("error", "Unknown error")
            # Same type as the async client. A GovernanceConnectionError
            # subclass, so existing handlers still catch it.
            raise GovernanceToolRefused(f"Tool {tool_name} failed: {error}")

    @staticmethod
    def _extract_503_retry_after(e: urllib.error.HTTPError) -> float:
        """Server-suggested delay from a 503: ``Retry-After`` header first,
        then the §3.2 body's ``retry_after_seconds``, else 5.0 (bounded by
        the errors-module cap either way)."""
        retry_after = parse_retry_after_header(e.headers.get("Retry-After"))
        if retry_after is not None:
            return retry_after
        try:
            body = json.loads(e.read().decode())
        except Exception:  # noqa: BLE001 — non-JSON 503 body
            body = None
        retry_after = extract_retry_after_seconds(body)
        return retry_after if retry_after is not None else 5.0
