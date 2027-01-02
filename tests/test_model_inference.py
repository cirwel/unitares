"""
Comprehensive tests for src/mcp_handlers/model_inference.py

Tests the handle_call_model tool handler with fully mocked external
API calls (OpenAI SDK).

IMPORTANT: privacy defaults to local, but an UNSTATED default no longer outranks
an explicit provider — see TestProviderPrivacyPrecedence. Many tests below still
pass privacy="cloud" explicitly; that is now belt-and-braces rather than the
workaround it originally was, and it is left in place so these tests keep
asserting one thing each.
"""

import json
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch, AsyncMock
from typing import Dict, Any

import pytest

# Ensure project root is on sys.path
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

# Ensure the historical OpenAI patch seam exists even when the openai package
# is not installed (CI environment). Runtime binds it to AsyncOpenAI.
import src.mcp_handlers.support.model_inference as _mi
if not hasattr(_mi, 'OpenAI'):
    _mi.OpenAI = None


def _parse_text_content(result):
    """
    Parse a TextContent or list-of-TextContent response from a tool handler.
    Returns the parsed JSON dict from the text field.
    """
    if isinstance(result, list):
        item = result[0]
    else:
        item = result
    # TextContent has a .text attribute that is a JSON string
    text = item.text if hasattr(item, "text") else str(item)
    return json.loads(text)


def _make_mock_response(content="Test response", tokens=42, model="gemini-flash", reasoning=None):
    """Create a mock OpenAI-style chat completion response.

    Ollama's OpenAI-compat adapter adds a `reasoning` field for
    thinking-style models (gemma4, deepseek-r1, etc.). Tests that exercise
    the reasoning fallback set reasoning=<str>. Default None ensures
    `getattr(message, "reasoning", None) or ""` evaluates to "" so
    non-reasoning-path tests behave as before.
    """
    mock_message = MagicMock()
    mock_message.content = content
    mock_message.reasoning = reasoning

    mock_choice = MagicMock()
    mock_choice.message = mock_message

    mock_usage = MagicMock()
    mock_usage.total_tokens = tokens

    mock_response = MagicMock()
    mock_response.choices = [mock_choice]
    mock_response.usage = mock_usage
    mock_response.model = model

    return mock_response


@pytest.fixture(autouse=True)
def _reset_ollama_probe_cache(monkeypatch):
    """The registry caches its blocking Ollama probe for a short TTL. Reset it
    before each test so socket-mocked availability is re-evaluated per test
    rather than served stale from a prior test within the TTL window.

    The local lane has no built-in model, so a model is named here; the
    tests for the unnamed case delete it."""
    from src.mcp_handlers.support import inference_registry

    monkeypatch.setenv("UNITARES_MODEL_ID", "gemma4:latest")

    inference_registry._ollama_probe_cache.update(
        {"ts": 0.0, "available": False, "primed": False}
    )
    yield


# =============================================================================
# Tests: OpenAI SDK unavailable
# =============================================================================

class TestOpenAIUnavailable:
    """Tests when OpenAI SDK is not installed."""

    @pytest.mark.asyncio
    async def test_returns_error_when_openai_not_available(self):
        """handle_call_model returns error when OPENAI_AVAILABLE is False."""
        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", False):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({"prompt": "test"})

        parsed = _parse_text_content(result)
        assert parsed["success"] is False
        assert "OpenAI SDK required" in parsed["error"]
        assert parsed.get("error_code") == "DEPENDENCY_MISSING"


# =============================================================================
# Tests: Missing prompt
# =============================================================================

class TestMissingPrompt:
    """Tests for missing required arguments."""

    @pytest.mark.asyncio
    async def test_returns_error_when_prompt_missing(self):
        """handle_call_model returns error when prompt is not provided."""
        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({})

        parsed = _parse_text_content(result)
        assert parsed["success"] is False


# =============================================================================
# Tests: Inference host registry
# =============================================================================

class TestInferenceHostRegistry:
    """Tests for list_inference_hosts and describe_inference_host."""

    @pytest.mark.asyncio
    async def test_explicit_full_inventory_includes_unconfigured_hosts(self):
        with patch("src.mcp_handlers.support.inference_registry._ollama_available", return_value=True), \
             patch("src.mcp_handlers.support.inference_registry._hf_token_present", return_value=False), \
             patch("src.mcp_handlers.support.inference_registry.served_models", return_value=None), \
             patch.dict(os.environ, {"UNITARES_MODEL_ID": "test-local:latest"}, clear=False):
            from src.mcp_handlers.support.model_inference import handle_list_inference_hosts
            result = await handle_list_inference_hosts({"include_unconfigured": True})

        parsed = _parse_text_content(result)
        host_ids = {host["host_id"] for host in parsed["hosts"]}
        assert parsed["success"] is True
        assert parsed["schema"] == "unitares.inference_hosts.v0"
        assert host_ids == {
            "ollama:local",
            "hf:router",
            "codex:host-adapter",
            "claude:host-adapter",
            "antigravity:host-adapter",
            "hermes:host-adapter",
            "muse:host-adapter",
            "grok:host-adapter",
            "opencode:host-adapter",
        }
        assert parsed["count"] == 9
        assert next(h for h in parsed["hosts"] if h["host_id"] == "ollama:local")["models"] == [
            "test-local:latest"
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("arguments", [{}, {"include_unconfigured": False}])
    async def test_list_inference_hosts_defaults_to_configured_hosts(self, arguments):
        with patch("src.mcp_handlers.support.inference_registry._ollama_available", return_value=True), \
             patch("src.mcp_handlers.support.inference_registry._hf_token_present", return_value=False):
            from src.mcp_handlers.support.model_inference import handle_list_inference_hosts
            result = await handle_list_inference_hosts(arguments)

        parsed = _parse_text_content(result)
        assert [host["host_id"] for host in parsed["hosts"]] == ["ollama:local"]
        assert parsed["count"] == 1

    @pytest.mark.asyncio
    async def test_list_inference_hosts_filters_provider_kind(self):
        with patch("src.mcp_handlers.support.inference_registry._hf_token_present", return_value=True):
            from src.mcp_handlers.support.model_inference import handle_list_inference_hosts
            result = await handle_list_inference_hosts({"provider_kind": "hf"})

        parsed = _parse_text_content(result)
        assert [host["host_id"] for host in parsed["hosts"]] == ["hf:router"]

    @pytest.mark.asyncio
    async def test_default_listing_keeps_configured_but_unavailable_hosts(self):
        from src.mcp_handlers.support import inference_registry as registry
        from src.mcp_handlers.support.model_inference import handle_list_inference_hosts

        with patch.object(registry, "_ollama_available", return_value=False), \
             patch.object(registry, "_hf_token_present", return_value=False):
            direct = registry.list_inference_hosts()
            parsed = _parse_text_content(await handle_list_inference_hosts({}))

        for hosts in (direct, parsed["hosts"]):
            assert "hf:router" not in {host["host_id"] for host in hosts}
            local = next(host for host in hosts if host["host_id"] == "ollama:local")
            assert local["configured"] is True
            assert local["available"] is False

    @pytest.mark.asyncio
    async def test_unconfigured_provider_filter_requires_full_inventory(self):
        from src.mcp_handlers.support.model_inference import handle_list_inference_hosts

        with patch("src.mcp_handlers.support.inference_registry._hf_token_present", return_value=False):
            default = _parse_text_content(await handle_list_inference_hosts({"provider_kind": "hf"}))
            full = _parse_text_content(await handle_list_inference_hosts({
                "provider_kind": "hf", "include_unconfigured": True,
            }))

        assert default["hosts"] == []
        assert default["count"] == 0
        assert full["count"] == 1
        assert full["hosts"][0]["host_id"] == "hf:router"
        assert full["hosts"][0]["configured"] is False

    @pytest.mark.asyncio
    async def test_unconfigured_host_is_describable_but_rejected_before_http(self):
        from src.mcp_handlers.support import model_inference as mi

        with patch("src.mcp_handlers.support.inference_registry._hf_token_present", return_value=False), \
             patch.object(mi, "OPENAI_AVAILABLE", True), \
             patch.object(mi, "OpenAI") as client:
            described = _parse_text_content(await mi.handle_describe_inference_host({"host_id": "hf:router"}))
            outcome = await mi.run_model_inference(mi.CallModelRequest(
                prompt="hello", host_id="hf:router", privacy="cloud", requesting_agent_uuid=None,
            ))

        assert described["host"]["configured"] is False
        assert described["host"]["available"] is False
        assert described["host"]["accepts_host_id_from"] == ["call_model", "consult"]
        assert outcome.failure.code == "INFERENCE_HOST_UNAVAILABLE"
        assert outcome.failure.execution_started is False
        client.assert_not_called()

    @pytest.mark.asyncio
    async def test_describe_inference_host_unknown_fails_closed(self):
        from src.mcp_handlers.support.model_inference import handle_describe_inference_host

        result = await handle_describe_inference_host({"host_id": "missing:host"})

        parsed = _parse_text_content(result)
        assert parsed["success"] is False
        assert parsed["error_code"] == "INFERENCE_HOST_NOT_FOUND"

    @pytest.mark.asyncio
    async def test_describe_inference_host_known_returns_host(self):
        """Positive path: a registered host_id resolves and reflects availability."""
        with patch(
            "src.mcp_handlers.support.inference_registry._ollama_available",
            return_value=True,
        ):
            from src.mcp_handlers.support.model_inference import handle_describe_inference_host

            result = await handle_describe_inference_host({"host_id": "ollama:local"})

        parsed = _parse_text_content(result)
        assert parsed["success"] is True
        assert parsed["host"]["host_id"] == "ollama:local"
        assert parsed["host"]["provider_kind"] == "ollama"
        assert parsed["host"]["available"] is True
        assert parsed["host"]["accepts_host_id_from"] == ["call_model", "consult"]
    def test_ollama_available_caches_probe_within_ttl(self):
        """The blocking socket probe runs once within the TTL, not per call —
        the bound on event-loop pressure from repeated host-registry reads."""
        from src.mcp_handlers.support import inference_registry

        with patch.object(
            inference_registry, "_probe_ollama_socket", return_value=True
        ) as probe:
            assert inference_registry._ollama_available() is True
            assert inference_registry._ollama_available() is True
            assert inference_registry._ollama_available() is True

        assert probe.call_count == 1


# =============================================================================
# Tests: invocation routing disclosure
# =============================================================================

class TestInvocationRoutingDisclosure:
    """The discovery reads must not point a caller at a tool that will reject
    the host they just asked about.

    `invocation.tool` is hardcoded "call_model" for every host and cannot be
    made host-correct without breaking the older clients it was frozen for, so
    the host-correct answer rides beside it as `recommended_tool`. These tests
    pin both halves: the legacy scalar stays put, and the new field agrees with
    the host's own `accepts_host_id_from` rather than being a second list to
    maintain.
    """

    @pytest.mark.asyncio
    async def test_describe_recommends_consult_for_host_adapters(self):
        """With delegate_inference deprecated in favour of consult, discovery
        recommends consult for every CLI host adapter while keeping the frozen
        legacy `invocation.tool` scalar untouched."""
        from src.mcp_handlers.support.model_inference import handle_describe_inference_host

        for host_id in ("codex:host-adapter", "claude:host-adapter"):
            result = await handle_describe_inference_host({"host_id": host_id})
            parsed = _parse_text_content(result)

            assert parsed["invocation"]["recommended_tool"] == "consult", host_id
            # The legacy scalar is preserved verbatim, and labelled.
            assert parsed["invocation"]["tool"] == "call_model", host_id
            assert parsed["invocation"]["tool_authoritative"] is False, host_id

    @pytest.mark.asyncio
    async def test_describe_recommends_consult_for_http_hosts(self):
        from src.mcp_handlers.support.model_inference import handle_describe_inference_host

        result = await handle_describe_inference_host({"host_id": "ollama:local"})
        parsed = _parse_text_content(result)

        assert parsed["invocation"]["recommended_tool"] == "consult"

    def test_recommended_tool_falls_back_when_only_deprecated_tools_accepted(self):
        from src.mcp_handlers.support.model_inference import _recommended_tool

        assert _recommended_tool({"accepts_host_id_from": ["call_model"]}) == "call_model"
        assert _recommended_tool({"accepts_host_id_from": ["delegate_inference"]}) == "delegate_inference"

    @pytest.mark.asyncio
    async def test_recommended_tool_never_contradicts_accepts_host_id_from(self):
        """The consistency rule, over every registered host: a recommendation
        that is not in the host's own accepted set is the drift this field was
        added to make impossible."""
        from src.mcp_handlers.support.model_inference import (
            handle_describe_inference_host,
            handle_list_inference_hosts,
        )

        listed = _parse_text_content(await handle_list_inference_hosts({"include_unconfigured": True}))
        assert listed["hosts"], "registry returned no hosts to check"

        for entry in listed["hosts"]:
            host_id = entry["host_id"]
            parsed = _parse_text_content(
                await handle_describe_inference_host({"host_id": host_id})
            )
            recommended = parsed["invocation"].get("recommended_tool")
            accepted = parsed["host"]["accepts_host_id_from"]

            assert recommended is not None, f"{host_id} recommends no tool"
            assert recommended in accepted, (
                f"{host_id} recommends {recommended}, which is not in {accepted}"
            )

    @pytest.mark.asyncio
    async def test_list_read_omits_recommended_tool(self):
        """The list read names no single host, so there is no host-correct
        answer to give — omitted rather than guessed."""
        from src.mcp_handlers.support.model_inference import handle_list_inference_hosts

        parsed = _parse_text_content(await handle_list_inference_hosts({}))

        assert "recommended_tool" not in parsed["invocation"]
        assert parsed["invocation"]["tool_authoritative"] is False
        assert "accepts_host_id_from" in parsed["invocation"]["routing_precedence"]

    def test_consult_can_be_recommended_for_explicit_host_selection(self):
        """The advisory facade now accepts a registered host_id."""
        from src.mcp_handlers.support.model_inference import _recommended_tool

        assert _recommended_tool({"accepts_host_id_from": ["consult"]}) == "consult"

    def test_no_host_and_malformed_accepts_yield_no_recommendation(self):
        from src.mcp_handlers.support.model_inference import _recommended_tool

        assert _recommended_tool(None) is None
        assert _recommended_tool({}) is None
        assert _recommended_tool({"accepts_host_id_from": "call_model"}) is None
        assert _recommended_tool({"accepts_host_id_from": []}) is None


# =============================================================================
# Tests: call_model reachability gate
# =============================================================================

class TestCallModelReachabilityGate:
    """call_model refuses hosts the registry says it cannot route to.

    Every test here patches OPENAI_AVAILABLE. The SDK check is the very first
    thing handle_call_model does, so without the patch these pass locally (where
    openai is installed) and fail in CI (where it is not) with
    DEPENDENCY_MISSING — asserting the wrong branch entirely. See the module
    docstring note about the CI environment.
    """

    @pytest.mark.asyncio
    async def test_unreachable_host_refused_with_reachability_error(self):
        """A built-but-unwired host fails as UNREACHABLE, not UNAVAILABLE,
        specifically through call_model.

        The distinction is the point: 'unavailable' tells the caller to go
        configure something, which cannot help when no code path within
        call_model routes to the host at all. This does NOT mean the host is
        uncallable anywhere: codex:host-adapter has a real route through
        delegate_inference (accepts_host_id_from=["delegate_inference"]) —
        see TestInvocationRoutingDisclosure. Only call_model's route is
        absent, which is exactly what this assertion proves and no more.
        """
        from src.mcp_handlers.support.model_inference import handle_call_model

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True):
            result = await handle_call_model({
                "prompt": "hi",
                "host_id": "codex:host-adapter",
            })

        parsed = _parse_text_content(result)
        assert parsed["success"] is False
        assert parsed["error_code"] == "INFERENCE_HOST_UNREACHABLE"

    @pytest.mark.asyncio
    async def test_unreachable_check_precedes_availability_check(self):
        """Even fully enabled, an unreachable host must not report as UNAVAILABLE."""
        from src.mcp_handlers.support import host_adapter as ha
        from src.mcp_handlers.support.model_inference import handle_call_model

        with patch.dict(
            os.environ,
            {
                "UNITARES_HOST_ADAPTER_ENABLED": "1",
                "AGENT_ORCHESTRATOR_BEARER_TOKEN": "tok",
            },
            clear=False,
        ), patch.object(ha.shutil, "which", lambda c: "/usr/bin/" + c), \
             patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True):
            result = await handle_call_model({
                "prompt": "hi",
                "host_id": "claude:host-adapter",
            })

        parsed = _parse_text_content(result)
        assert parsed["success"] is False
        assert parsed["error_code"] == "INFERENCE_HOST_UNREACHABLE"

    @pytest.mark.asyncio
    async def test_unknown_host_still_fails_closed_as_not_found(self):
        from src.mcp_handlers.support.model_inference import handle_call_model

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True):
            result = await handle_call_model({"prompt": "hi", "host_id": "nope:host"})

        parsed = _parse_text_content(result)
        assert parsed["success"] is False
        assert parsed["error_code"] == "INFERENCE_HOST_NOT_FOUND"

    @pytest.mark.asyncio
    async def test_registry_handler_drift_reports_as_unsupported(self):
        """The drift branch is unreachable via any registered host — cover it anyway.

        Once the registry gates on `accepts_host_id_from`, no host in
        `_base_hosts()` can reach the `provider_kind` dispatch without a matching
        branch, so `INFERENCE_HOST_UNSUPPORTED` becomes dead in production. It is
        not dead code though: it is what fires when someone registers a host that
        *claims* call_model validity and forgets the route — the exact drift the
        two-source design admits. Simulating that host is the only way to prove
        the detector still detects.
        """
        from src.mcp_handlers.support import model_inference as mi

        drifted = {
            "host_id": "future:thing",
            "provider_kind": "some_new_kind",
            "configured": True,
            "available": True,
            "accepts_host_id_from": ["call_model"],  # claims validity...
        }                                            # ...with no route below.

        with patch.object(mi, "get_inference_host", return_value=drifted), \
             patch.object(mi, "OPENAI_AVAILABLE", True):
            result = await mi.handle_call_model({
                "prompt": "hi",
                "host_id": "future:thing",
            })

        parsed = _parse_text_content(result)
        assert parsed["success"] is False
        assert parsed["error_code"] == "INFERENCE_HOST_UNSUPPORTED"
        assert "drift" in json.dumps(parsed).lower()



# =============================================================================
# Tests: Provider routing - Ollama (local / privacy=local)
# =============================================================================

class TestOllamaRouting:
    """Tests for Ollama (local) provider routing.

    Note: privacy defaults to "local", so Ollama is the default path
    unless privacy is explicitly set to something else.
    """

    @pytest.mark.asyncio
    async def test_privacy_local_routes_to_ollama(self):
        """privacy=local (the default) routes to Ollama."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response(
            content="ollama response", model="llama3:70b"
        )

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Hello",
                "privacy": "local",
            })

        parsed = _parse_text_content(result)
        assert parsed["success"] is True
        assert parsed["routed_via"] == "ollama"
        assert parsed["response"] == "ollama response"

    @pytest.mark.asyncio
    async def test_default_privacy_routes_to_ollama(self):
        """Default privacy (no explicit value) routes to Ollama since default is 'local'."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response(
            content="default ollama", model="llama3:70b"
        )

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Hello",
            })

        parsed = _parse_text_content(result)
        assert parsed["success"] is True
        assert parsed["routed_via"] == "ollama"

    @pytest.mark.asyncio
    async def test_provider_ollama_routes_correctly(self):
        """provider=ollama routes to Ollama endpoint."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response(
            content="ollama direct", model="llama3:70b"
        )

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance) as mock_openai:
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Hello",
                "provider": "ollama",
                "privacy": "cloud",  # must bypass default privacy=local
            })

        # Verify OpenAI was created with Ollama endpoint
        mock_openai.assert_called_once()
        call_kwargs = mock_openai.call_args
        assert "localhost:11434" in call_kwargs[1]["base_url"]
        assert call_kwargs[1]["api_key"] == "ollama"

        parsed = _parse_text_content(result)
        assert parsed["success"] is True
        assert parsed["routed_via"] == "ollama"

    @pytest.mark.asyncio
    async def test_ollama_auto_without_a_named_model_is_refused(self, monkeypatch):
        """Ollama with model=auto and no UNITARES_MODEL_ID: there is no built-in
        model, so the call is refused before any client is made."""
        monkeypatch.delenv("UNITARES_MODEL_ID", raising=False)
        mock_openai = MagicMock()

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", mock_openai):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Hello",
                "provider": "ollama",
                "model": "auto",
            })

        parsed = _parse_text_content(result)
        assert parsed["success"] is False
        assert parsed["error_code"] == "MODEL_NOT_CONFIGURED"
        assert "UNITARES_MODEL_ID" in parsed["error"]
        mock_openai.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("privacy", ["local", "auto"])
    async def test_fresh_install_never_uses_an_incidental_ollama_model(self, monkeypatch, privacy):
        for name in ("UNITARES_MODEL_ID", "UNITARES_MODEL_BASE_URL", "HF_TOKEN", "HUGGINGFACE_TOKEN"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setattr(_mi, "_ollama_available", lambda: True)
        discovery = MagicMock(side_effect=AssertionError("unexpected default-model discovery"))
        monkeypatch.setattr("src.local_inference_env.served_models", discovery)
        client = MagicMock()
        monkeypatch.setattr(_mi, "OPENAI_AVAILABLE", True)
        monkeypatch.setattr(_mi, "OpenAI", client)

        result = await _mi.handle_call_model({
            "prompt": "Do not send this to an incidental local model",
            "model": "auto", "provider": "auto", "privacy": privacy,
        })

        parsed = _parse_text_content(result)
        assert parsed["success"] is False
        assert parsed["error_code"] == "MODEL_NOT_CONFIGURED"
        discovery.assert_not_called()
        client.assert_not_called()

    @pytest.mark.asyncio
    async def test_auto_uses_the_endpoints_only_served_model(self, monkeypatch):
        """An explicitly connected endpoint can supply its sole served model."""
        monkeypatch.delenv("UNITARES_MODEL_ID", raising=False)
        monkeypatch.setenv("UNITARES_MODEL_BASE_URL", "http://localhost:11434/v1")
        monkeypatch.setattr(
            "src.local_inference_env.served_models", lambda *a, **k: ("only:1b",)
        )
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response(
            model="only:1b"
        )

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            from src.mcp_handlers.support.model_inference import handle_call_model
            await handle_call_model({"prompt": "Hello", "provider": "ollama", "model": "auto"})

        call_kwargs = mock_client_instance.chat.completions.create.call_args[1]
        assert call_kwargs["model"] == "only:1b"

    @pytest.mark.asyncio
    async def test_explicit_model_needs_no_named_default(self, monkeypatch):
        """A caller-named model is sent as is when UNITARES_MODEL_ID is unset."""
        monkeypatch.delenv("UNITARES_MODEL_ID", raising=False)
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response(
            model="qwen3:8b"
        )

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            from src.mcp_handlers.support.model_inference import handle_call_model
            await handle_call_model({
                "prompt": "Hello",
                "provider": "ollama",
                "model": "qwen3:8b",
            })

        call_kwargs = mock_client_instance.chat.completions.create.call_args[1]
        assert call_kwargs["model"] == "qwen3:8b"

    @pytest.mark.asyncio
    async def test_ollama_auto_respects_unitares_model_id_env(self, monkeypatch):
        """UNITARES_MODEL_ID names the model model=auto resolves to."""
        monkeypatch.setenv("UNITARES_MODEL_ID", "qwen3-coder-next:latest")
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response(
            model="qwen3-coder-next:latest"
        )

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Hello",
                "provider": "ollama",
                "model": "auto",
            })

        call_kwargs = mock_client_instance.chat.completions.create.call_args[1]
        assert call_kwargs["model"] == "qwen3-coder-next:latest"

    @pytest.mark.asyncio
    async def test_ollama_preserves_llama_3_1_8b_model(self):
        """llama-3.1-8b is NOT silently rewritten to llama3:70b (was a router bug)."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response(
            model="llama-3.1-8b"
        )

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Hello",
                "privacy": "local",
                "model": "llama-3.1-8b",
            })

        call_kwargs = mock_client_instance.chat.completions.create.call_args[1]
        assert call_kwargs["model"] == "llama-3.1-8b"

    @pytest.mark.asyncio
    async def test_ollama_preserves_specified_model(self):
        """Ollama preserves a specific model name when not 'auto'."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response(
            model="my-custom-model"
        )

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Hello",
                "privacy": "local",
                "model": "my-custom-model",
            })

        call_kwargs = mock_client_instance.chat.completions.create.call_args[1]
        assert call_kwargs["model"] == "my-custom-model"

    @pytest.mark.asyncio
    async def test_ollama_model_not_found_error_points_at_ollama_list(self):
        """Model-not-found recovery hint mentions `ollama list`, not stale model names."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.side_effect = Exception(
            "model 'nonexistent-model' not found"
        )

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "test",
                "provider": "ollama",
                "model": "nonexistent-model",
            })

        parsed = _parse_text_content(result)
        assert parsed["success"] is False
        assert parsed.get("error_code") == "MODEL_NOT_AVAILABLE"
        recovery_action = parsed["recovery"]["action"]
        assert "ollama list" in recovery_action
        assert "nonexistent-model" in recovery_action
        # Stale recommendations must be gone
        assert "qwen2.5:14b" not in recovery_action
        assert "llama-3.1-8b" not in recovery_action


# =============================================================================
# Tests: Provider routing - Hugging Face
# =============================================================================

class TestHuggingFaceRouting:
    """Tests for Hugging Face Inference Provider routing.

    These pass privacy="cloud" explicitly. That is no longer required to reach
    the HF lane — provider="hf" alone suffices — but stating it keeps each test
    pinned to one behaviour. TestProviderPrivacyPrecedence covers the implicit
    case.
    """

    @pytest.mark.asyncio
    async def test_hf_provider_requires_token(self):
        """HF provider returns error when no token is set."""
        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch.dict("os.environ", {}, clear=True):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Hello",
                "provider": "hf",
                "privacy": "cloud",
            })

        parsed = _parse_text_content(result)
        assert parsed["success"] is False
        assert "HF_TOKEN" in parsed["error"]
        assert parsed.get("error_code") == "MISSING_CONFIG"

    @pytest.mark.asyncio
    async def test_hf_provider_with_token(self):
        """HF provider works when token is set."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response(
            content="hf response", model="deepseek-ai/DeepSeek-R1:fastest"
        )

        env = {"HF_TOKEN": "hf_test_token_123"}
        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance) as mock_openai, \
             patch.dict("os.environ", env, clear=False):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Hello",
                "provider": "hf",
                "privacy": "cloud",
            })

        mock_openai.assert_called_once()
        call_kwargs = mock_openai.call_args[1]
        assert "router.huggingface.co" in call_kwargs["base_url"]
        assert call_kwargs["api_key"] == "hf_test_token_123"

        parsed = _parse_text_content(result)
        assert parsed["success"] is True
        assert parsed["routed_via"] == "huggingface"

    @pytest.mark.asyncio
    async def test_explicit_local_privacy_keeps_an_hf_style_model_id_off_the_hf_lane(self):
        """An HF-style id under provider='auto' and an explicit privacy='local'
        is a model name for the local endpoint: the prompt never reaches HF."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response()
        env = {"HF_TOKEN": "hf_test_token"}
        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance) as mock_openai, \
             patch.dict("os.environ", env, clear=False):
            from src.mcp_handlers.support.model_inference import handle_call_model
            await handle_call_model({
                "prompt": "Hello",
                "provider": "auto",
                "model": "Qwen/Qwen3-8B",
                "privacy": "local",
            })

        mock_openai.assert_called_once()
        call_kwargs = mock_openai.call_args[1]
        assert "huggingface.co" not in call_kwargs["base_url"]
        assert call_kwargs["api_key"] != "hf_test_token"

    @pytest.mark.asyncio
    async def test_hf_strips_hf_prefix_from_model(self):
        """HF provider strips 'hf:' prefix from model name."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response()

        env = {"HF_TOKEN": "hf_test_token"}
        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance), \
             patch.dict("os.environ", env, clear=False):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Hello",
                "provider": "hf",
                "privacy": "cloud",
                "model": "hf:my-org/my-model",
            })

        call_kwargs = mock_client_instance.chat.completions.create.call_args[1]
        # Should strip "hf:" and add ":fastest"
        assert call_kwargs["model"] == "my-org/my-model:fastest"

    @pytest.mark.asyncio
    async def test_hf_model_with_colon_not_doubled(self):
        """HF provider does not add :fastest if model already has a colon."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response()

        env = {"HF_TOKEN": "hf_test_token"}
        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance), \
             patch.dict("os.environ", env, clear=False):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Hello",
                "provider": "hf",
                "privacy": "cloud",
                "model": "deepseek-ai/DeepSeek-R1:cheapest",
            })

        call_kwargs = mock_client_instance.chat.completions.create.call_args[1]
        assert call_kwargs["model"] == "deepseek-ai/DeepSeek-R1:cheapest"

    @pytest.mark.asyncio
    async def test_hf_auto_detection_by_model_prefix(self):
        """Auto-detects HF provider when model starts with deepseek-ai/."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response()

        env = {"HF_TOKEN": "hf_test_token"}
        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance), \
             patch.dict("os.environ", env, clear=False):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Hello",
                "provider": "auto",
                "model": "deepseek-ai/DeepSeek-V2",
                "privacy": "cloud",
            })

        parsed = _parse_text_content(result)
        assert parsed["success"] is True
        assert parsed["routed_via"] == "huggingface"

    @pytest.mark.asyncio
    async def test_hf_default_model_for_auto(self):
        """HF with model=auto defaults to deepseek-ai/DeepSeek-R1:fastest."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response()

        env = {"HF_TOKEN": "hf_test_token"}
        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance), \
             patch.dict("os.environ", env, clear=False):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Hello",
                "provider": "hf",
                "privacy": "cloud",
                "model": "auto",
            })

        call_kwargs = mock_client_instance.chat.completions.create.call_args[1]
        assert call_kwargs["model"] == "deepseek-ai/DeepSeek-R1:fastest"


# =============================================================================
# Tests: Gemini provider removed
# =============================================================================
# The Gemini provider was removed in fix/drop-gemini-provider. The router
# exposes only "ollama", "hf", and "auto" now. If Gemini support is restored
# later, restore TestGeminiRouting and routed_via="gemini-direct" coverage.


# =============================================================================
# Tests: Provider routing - Auto selection
# =============================================================================

class TestAutoProviderSelection:
    """Tests for auto provider selection logic.

    These tests use privacy="cloud" + provider="auto" to test the full
    auto-selection logic (Ollama check via socket, fallback chain).
    """

    @pytest.mark.asyncio
    async def test_auto_selects_ollama_when_available(self):
        """Auto provider prefers Ollama when it is running."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response(
            model="gemma3:27b"
        )

        # Mock socket to simulate Ollama running
        mock_socket = MagicMock()
        mock_socket.connect_ex.return_value = 0  # Connected successfully

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance), \
             patch("socket.socket", return_value=mock_socket):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Hello",
                "provider": "auto",
                "privacy": "cloud",
                "model": "auto",
            })

        parsed = _parse_text_content(result)
        assert parsed["success"] is True
        assert parsed["routed_via"] == "ollama"

    @pytest.mark.asyncio
    async def test_auto_without_a_named_model_falls_back_to_hf(self, monkeypatch):
        """Ollama answers but no model is named: auto routing (which allows
        cloud) uses the HF fallback rather than refusing."""
        monkeypatch.delenv("UNITARES_MODEL_ID", raising=False)
        monkeypatch.setenv("HF_TOKEN", "hf_test_token")
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response(
            model="deepseek-ai/DeepSeek-R1:fastest"
        )
        mock_socket = MagicMock()
        mock_socket.connect_ex.return_value = 0  # Ollama is up

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance), \
             patch("socket.socket", return_value=mock_socket):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Hello",
                "provider": "auto",
                "privacy": "cloud",
                "model": "auto",
            })

        parsed = _parse_text_content(result)
        assert parsed["success"] is True
        assert parsed["routed_via"] == "huggingface"

    @pytest.mark.asyncio
    async def test_auto_without_a_named_model_or_hf_token_is_refused(self, monkeypatch):
        monkeypatch.delenv("UNITARES_MODEL_ID", raising=False)
        monkeypatch.delenv("HF_TOKEN", raising=False)
        monkeypatch.delenv("HUGGINGFACE_TOKEN", raising=False)
        mock_openai = MagicMock()
        mock_socket = MagicMock()
        mock_socket.connect_ex.return_value = 0  # Ollama is up

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", mock_openai), \
             patch("socket.socket", return_value=mock_socket):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Hello",
                "provider": "auto",
                "privacy": "cloud",
                "model": "auto",
            })

        parsed = _parse_text_content(result)
        assert parsed["success"] is False
        assert parsed["error_code"] == "MODEL_NOT_CONFIGURED"
        mock_openai.assert_not_called()

    @pytest.mark.asyncio
    async def test_auto_falls_back_to_hf_when_ollama_down(self):
        """Auto provider falls back to HF when Ollama is not running and HF_TOKEN is set."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response(
            model="deepseek-ai/DeepSeek-R1:fastest"
        )

        mock_socket = MagicMock()
        mock_socket.connect_ex.return_value = 1  # No Ollama

        env = {"HF_TOKEN": "hf_test_token"}
        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance), \
             patch("socket.socket", return_value=mock_socket), \
             patch.dict("os.environ", env, clear=True):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Hello",
                "provider": "auto",
                "privacy": "cloud",
                "model": "auto",
            })

        parsed = _parse_text_content(result)
        assert parsed["success"] is True
        assert parsed["routed_via"] == "huggingface"

    @pytest.mark.asyncio
    async def test_auto_ignores_google_key_when_set(self, monkeypatch):
        """GOOGLE_AI_API_KEY is not consulted by the auto fallback anymore."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response(
            model="deepseek-ai/DeepSeek-R1:fastest"
        )

        mock_socket = MagicMock()
        mock_socket.connect_ex.return_value = 1  # No Ollama

        # Google key present but should be ignored; HF should win.
        monkeypatch.delenv("UNITARES_MODEL_ID", raising=False)
        env = {"GOOGLE_AI_API_KEY": "ignored_key", "HF_TOKEN": "hf_test_token"}
        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance), \
             patch("socket.socket", return_value=mock_socket), \
             patch.dict("os.environ", env, clear=True):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Hello",
                "provider": "auto",
                "privacy": "cloud",
                "model": "auto",
            })

        parsed = _parse_text_content(result)
        assert parsed["success"] is True
        assert parsed["routed_via"] == "huggingface"

    @pytest.mark.asyncio
    async def test_auto_returns_error_when_nothing_available(self):
        """Auto provider returns error when Ollama is down and HF_TOKEN absent.

        GOOGLE_AI_API_KEY no longer counts — Gemini was removed.
        """
        mock_socket = MagicMock()
        mock_socket.connect_ex.return_value = 1  # No Ollama

        # Even with GOOGLE_AI_API_KEY set, there's no provider available.
        env = {"GOOGLE_AI_API_KEY": "test_key"}
        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("socket.socket", return_value=mock_socket), \
             patch.dict("os.environ", env, clear=True):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Hello",
                "provider": "auto",
                "privacy": "cloud",
                "model": "auto",
            })

        parsed = _parse_text_content(result)
        assert parsed["success"] is False
        assert "No provider available" in parsed["error"]
        assert "HF_TOKEN" in parsed["error"]


# =============================================================================
# Tests: Unknown provider rejection (Pydantic-blocked at MCP boundary,
# but direct callers must still get a clean error)
# =============================================================================

class TestUnknownProvider:
    """Tests that an unknown provider value returns INVALID_PROVIDER."""

    @pytest.mark.asyncio
    async def test_unknown_provider_rejected(self):
        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Hello",
                "provider": "openai",
                "privacy": "cloud",
                "model": "gpt-4",
            })

        parsed = _parse_text_content(result)
        assert parsed["success"] is False
        assert parsed.get("error_code") == "INVALID_PROVIDER"
        assert "openai" in parsed["error"]


# =============================================================================
# Tests: Reasoning-field fallback (thinking-style models)
# =============================================================================

class TestReasoningFallback:
    """Tests for the Ollama/gemma4 empty-content + reasoning fallback.

    When a thinking-style model (gemma4, deepseek-r1) runs out of max_tokens
    while reasoning, `message.content` is empty but `message.reasoning` holds
    the trace. The router should surface the reasoning so callers see
    something instead of an empty string.
    """

    @pytest.mark.asyncio
    async def test_empty_content_with_reasoning_returns_reasoning(self):
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response(
            content="",
            reasoning="Step 1: Analyze the problem. Step 2: ...",
            model="gemma4:latest",
        )

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Hello",
                "provider": "ollama",
                "model": "gemma4:latest",
            })

        parsed = _parse_text_content(result)
        assert parsed["success"] is True
        assert "Step 1: Analyze the problem" in parsed["response"]
        # The fallback prepends a marker so callers can tell they got thinking,
        # not a final answer.
        assert "token limit" in parsed["response"].lower()

    @pytest.mark.asyncio
    async def test_empty_content_with_no_reasoning_returns_empty(self):
        """If both content and reasoning are empty, pass through empty (don't fabricate)."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response(
            content="",
            reasoning=None,
            model="gemma4:latest",
        )

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Hello",
                "provider": "ollama",
                "model": "gemma4:latest",
            })

        parsed = _parse_text_content(result)
        assert parsed["success"] is True
        assert parsed["response"] == ""

    @pytest.mark.asyncio
    async def test_content_present_reasoning_ignored(self):
        """When content is non-empty, reasoning is ignored (no concatenation)."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response(
            content="The answer is 42.",
            reasoning="I considered many options before landing on 42.",
            model="gemma4:latest",
        )

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "What is the answer?",
                "provider": "ollama",
                "model": "gemma4:latest",
            })

        parsed = _parse_text_content(result)
        assert parsed["success"] is True
        assert parsed["response"] == "The answer is 42."
        # Reasoning trace must not leak into the visible response when content
        # is the authoritative answer.
        assert "I considered many options" not in parsed["response"]


# =============================================================================
# Tests: Response content and energy cost
# =============================================================================

class TestResponseContent:
    """Tests for response content, tokens, and energy cost."""

    @pytest.mark.asyncio
    async def test_response_includes_all_fields(self):
        """Successful response includes all expected fields."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response(
            content="The answer is 42", tokens=100, model="gemini-flash"
        )

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "What is the meaning of life?",
                "provider": "ollama",
            })

        parsed = _parse_text_content(result)
        assert parsed["success"] is True
        assert parsed["response"] == "The answer is 42"
        assert parsed["tokens_used"] == 100
        assert "model_used" in parsed
        assert "energy_cost" in parsed
        assert "routed_via" in parsed
        assert "task_type" in parsed
        assert parsed["inference"]["schema"] == "unitares.inference_result.v0"
        assert parsed["inference"]["host_id"] == "ollama:local"
        assert parsed["inference"]["provider_kind"] == "ollama"
        assert parsed["inference"]["model_used"] == parsed["model_used"]
        assert parsed["inference"]["tokens_used"] == parsed["tokens_used"]
        assert parsed["inference"]["prompt_hash"].startswith("sha256:")
        assert parsed["inference"]["response_hash"].startswith("sha256:")
        assert isinstance(parsed["inference"]["latency_ms"], int)
        assert "message" in parsed

    @pytest.mark.asyncio
    async def test_unreachable_host_id_fails_before_model_call(self):
        """Subscription-backed placeholders are visible but not callable.

        Was asserted as UNAVAILABLE, which named the wrong cause: these hosts do
        not become callable when configured, because no code path routes to
        them. UNREACHABLE is the honest code, and the check now runs first so
        the caller is never told to go configure something that cannot help.
        """
        mock_client_instance = MagicMock()

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Hello",
                "host_id": "claude:host-adapter",
            })

        parsed = _parse_text_content(result)
        assert parsed["success"] is False
        assert parsed["error_code"] == "INFERENCE_HOST_UNREACHABLE"
        mock_client_instance.chat.completions.create.assert_not_called()

    # `test_energy_cost_free_tier_flash` removed: gemini-flash is no longer a
    # supported model after #80 dropped the Gemini provider; the free-tier
    # classifier now only matches llama/qwen/gemma. The llama variant below
    # exercises the same free-tier branch.

    @pytest.mark.asyncio
    async def test_energy_cost_free_tier_llama(self):
        """Free tier models (llama) get low energy cost."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response(
            model="llama3:70b"
        )

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "test",
                "provider": "ollama",
                "model": "llama-3.1-8b",
            })

        parsed = _parse_text_content(result)
        assert parsed["energy_cost"] == 0.01

    # `test_energy_cost_pro_tier` removed: the 0.02 "pro tier" branch no
    # longer exists. After #80 dropped Gemini, the energy cost has two tiers:
    # free (0.01) for llama/qwen/gemma, default (0.03) otherwise. The default
    # tier is covered by `test_energy_cost_default_tier` below.

    @pytest.mark.asyncio
    async def test_energy_cost_default_tier(self):
        """Unknown models get default energy cost."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response(
            model="custom-model"
        )

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "test",
                "provider": "ollama",
                "model": "custom-model",
            })

        parsed = _parse_text_content(result)
        assert parsed["energy_cost"] == 0.03

    @pytest.mark.asyncio
    async def test_handles_missing_usage_attribute(self):
        """Handles responses without usage attribute gracefully."""
        mock_response = _make_mock_response()
        del mock_response.usage  # Remove usage attribute

        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = mock_response

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "test",
                "provider": "ollama",
            })

        parsed = _parse_text_content(result)
        assert parsed["success"] is True
        assert parsed["tokens_used"] == 0


# =============================================================================
# Tests: Parameter handling
# =============================================================================

class TestParameterHandling:
    """Tests for optional parameter parsing."""

    @pytest.mark.asyncio
    async def test_default_parameters(self):
        """Default parameters are applied when not specified."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response()

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "test",
                "provider": "ollama",
            })

        # Verify parameters passed to chat.completions.create
        call_kwargs = mock_client_instance.chat.completions.create.call_args[1]
        assert call_kwargs["max_tokens"] == 2048
        assert call_kwargs["temperature"] == 0.7

    @pytest.mark.asyncio
    async def test_custom_parameters(self):
        """Custom parameters override defaults."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response()

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "test",
                "provider": "ollama",
                "max_tokens": "1000",
                "temperature": "0.3",
            })

        call_kwargs = mock_client_instance.chat.completions.create.call_args[1]
        assert call_kwargs["max_tokens"] == 1000
        assert call_kwargs["temperature"] == pytest.approx(0.3)

    @pytest.mark.asyncio
    async def test_task_type_included_in_response(self):
        """task_type parameter is included in response."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response()

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "test",
                "provider": "ollama",
                "task_type": "analysis",
            })

        parsed = _parse_text_content(result)
        assert parsed["task_type"] == "analysis"

    @pytest.mark.asyncio
    async def test_prompt_passed_to_messages(self):
        """The prompt is correctly passed in messages to the API."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response()

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Analyze this code for bugs",
                "provider": "ollama",
            })

        call_kwargs = mock_client_instance.chat.completions.create.call_args[1]
        assert call_kwargs["messages"] == [{"role": "user", "content": "Analyze this code for bugs"}]


# =============================================================================
# Tests: Error handling
# =============================================================================

class TestErrorHandling:
    """Tests for API call error handling."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status,reason", [(401, "auth"), (402, "quota"), (429, "quota")])
    async def test_hf_observed_failure_gates_every_route_then_recovers(self, monkeypatch, status, reason):
        from src.mcp_handlers.support import host_availability as ha
        from src.mcp_handlers.support import inference_registry as registry

        now = [1_790_000_000.0]
        monkeypatch.setattr(ha.time, "time", lambda: now[0])
        monkeypatch.setenv("HF_TOKEN", "hf_test_token")
        monkeypatch.setattr(registry, "_ollama_available", lambda: False)
        monkeypatch.setattr(_mi, "_ollama_available", lambda: False)
        monkeypatch.setattr(_mi, "OPENAI_AVAILABLE", True)
        error = Exception("You have no remaining credits; private provider error")
        error.status_code = status
        client = MagicMock()
        client.chat.completions.create.side_effect = error
        factory = MagicMock(return_value=client)
        monkeypatch.setattr(_mi, "OpenAI", factory)

        initial = await _mi.run_model_inference(_mi.CallModelRequest(
            prompt="hello", requesting_agent_uuid=None, provider="hf",
        ))
        assert not initial.ok
        assert initial.failure.details["provider_unavailable"]["reason"] == reason
        hosts = _parse_text_content(await _mi.handle_list_inference_hosts({}))
        hf = next(host for host in hosts["hosts"] if host["host_id"] == "hf:router")
        assert hf["configured"] is True
        assert hf["available"] is False
        assert hf["cooldown"]["reason"] == reason
        assert "private provider error" not in json.dumps(hf)
        assert hf["accepts_host_id_from"] == ["call_model", "consult"]

        for route in (
            {"host_id": "hf:router"},
            {"provider": "hf"},
            {"model": "hf:org/model"},
            {"provider": "auto", "privacy": "cloud"},
        ):
            blocked = await _mi.run_model_inference(_mi.CallModelRequest(
                prompt="hello", requesting_agent_uuid=None, **route,
            ))
            assert blocked.failure.code == "INFERENCE_HOST_UNAVAILABLE"
            assert blocked.failure.details["dispatch_phase"] == "preflight"
            assert blocked.failure.execution_started is False
            assert hf["cooldown"]["retry_after"] in blocked.failure.recovery["action"]
        assert factory.call_count == 1

        # Expiry allows one ordinary attempt; success clears the failure history.
        now[0] += ha.BACKOFF_BASE_S + 1
        assert registry.get_inference_host("hf:router")["available"] is True
        client.chat.completions.create.side_effect = None
        client.chat.completions.create.return_value = _make_mock_response()
        recovered = await _mi.run_model_inference(_mi.CallModelRequest(
            prompt="hello", requesting_agent_uuid=None, host_id="hf:router",
        ))
        assert recovered.ok
        assert "hf:router" not in ha._state
        assert registry.get_inference_host("hf:router")["cooldown"] is None

    @pytest.mark.asyncio
    async def test_hf_success_uses_bounded_deferred_cooldown_clear(self, monkeypatch):
        """A successful HF inference returns once the inline clear budget elapses
        without cancelling clear_async (pinning run_model_inference -> _clear_hf_cooldown_bounded)."""
        import asyncio
        from src.mcp_handlers.support import host_availability as ha
        from src.mcp_handlers.support import inference_registry as registry

        release = asyncio.Event()
        completed = asyncio.Event()
        cancelled = False

        async def _hung_clear(host_id: str, **kwargs) -> None:
            nonlocal cancelled
            try:
                await release.wait()
                completed.set()
            except asyncio.CancelledError:
                cancelled = True
                raise

        monkeypatch.setenv("HF_TOKEN", "hf_test_token")
        monkeypatch.setattr(registry, "_ollama_available", lambda: False)
        monkeypatch.setattr(_mi, "_ollama_available", lambda: False)
        monkeypatch.setattr(_mi, "OPENAI_AVAILABLE", True)
        monkeypatch.setattr(_mi, "_HF_COOLDOWN_CLEAR_BUDGET_S", 0.02)
        monkeypatch.setattr(ha, "clear_async", _hung_clear)
        client = MagicMock()
        client.chat.completions.create.return_value = _make_mock_response()
        monkeypatch.setattr(_mi, "OpenAI", lambda **kwargs: client)

        outcome = await asyncio.wait_for(
            _mi.run_model_inference(_mi.CallModelRequest(
                prompt="hello", requesting_agent_uuid=None, provider="hf",
            )),
            timeout=1.0,
        )
        assert outcome.ok
        assert not cancelled
        assert not completed.is_set()

        release.set()
        await asyncio.wait_for(completed.wait(), timeout=1.0)
        assert not cancelled
        await asyncio.sleep(0)
        assert not _mi._deferred_cooldown_tasks

    @pytest.mark.asyncio
    @pytest.mark.parametrize("provider,status", [
        ("hf", 403), ("hf", 404), ("hf", 500), ("hf", None), ("ollama", 402),
    ])
    async def test_non_account_failures_do_not_disable_hf(self, monkeypatch, provider, status):
        from src.mcp_handlers.support import host_availability as ha

        monkeypatch.setenv("HF_TOKEN", "hf_test_token")
        monkeypatch.setattr(_mi, "OPENAI_AVAILABLE", True)
        error = Exception("private error with quota words but no account failure")
        error.status_code = status
        client = MagicMock()
        client.chat.completions.create.side_effect = error
        monkeypatch.setattr(_mi, "OpenAI", lambda **kwargs: client)
        result = await _mi.run_model_inference(_mi.CallModelRequest(
            prompt="hello", requesting_agent_uuid=None, provider=provider,
        ))
        assert not result.ok
        assert ha.cooldown("hf:router") is None

    @pytest.mark.asyncio
    async def test_timeout_error(self):
        """Timeout errors get specific error code."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.side_effect = Exception("Request timeout exceeded")

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "test",
                "provider": "ollama",
            })

        parsed = _parse_text_content(result)
        assert parsed["success"] is False
        assert parsed.get("error_code") == "TIMEOUT"

    @pytest.mark.asyncio
    async def test_rate_limit_error(self):
        """Rate limit errors get specific error code."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.side_effect = Exception("Rate limit exceeded")

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "test",
                "provider": "ollama",
            })

        parsed = _parse_text_content(result)
        assert parsed["success"] is False
        assert parsed.get("error_code") == "RATE_LIMIT_EXCEEDED"

    @pytest.mark.asyncio
    async def test_model_not_found_error(self):
        """Model not found errors get specific error code."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.side_effect = Exception("Model not found: bad-model")

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "test",
                "provider": "ollama",
                "model": "bad-model",
            })

        parsed = _parse_text_content(result)
        assert parsed["success"] is False
        assert parsed.get("error_code") == "MODEL_NOT_AVAILABLE"

    @pytest.mark.asyncio
    async def test_invalid_model_error(self):
        """'invalid' in error message triggers MODEL_NOT_AVAILABLE."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.side_effect = Exception("invalid model specified")

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "test",
                "provider": "ollama",
            })

        parsed = _parse_text_content(result)
        assert parsed["success"] is False
        assert parsed.get("error_code") == "MODEL_NOT_AVAILABLE"

    @pytest.mark.asyncio
    async def test_generic_error(self):
        """Generic errors get INFERENCE_ERROR code."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.side_effect = Exception("Something went wrong")

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "test",
                "provider": "ollama",
            })

        parsed = _parse_text_content(result)
        assert parsed["success"] is False
        assert parsed.get("error_code") == "INFERENCE_ERROR"

    @pytest.mark.asyncio
    async def test_error_includes_recovery_info(self):
        """Error responses include recovery guidance."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.side_effect = Exception("Something broke")

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "test",
                "provider": "ollama",
            })

        parsed = _parse_text_content(result)
        assert parsed["success"] is False
        assert "recovery" in parsed

    @pytest.mark.asyncio
    async def test_error_includes_model_details(self):
        """Error responses include model/base_url/task_type details."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.side_effect = Exception("Something broke")

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "test",
                "provider": "ollama",
                "task_type": "analysis",
            })

        parsed = _parse_text_content(result)
        assert parsed["success"] is False
        # The error details include model_requested, base_url, task_type
        assert "task_type" in parsed or "model_requested" in parsed

    @pytest.mark.asyncio
    async def test_failed_attempt_names_its_registry_route(self):
        """A failed call says where it was tried: registry host, not base_url."""
        from src.mcp_handlers.support.model_inference import (
            CallModelRequest,
            run_model_inference,
        )

        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.side_effect = Exception("Something broke")

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            outcome = await run_model_inference(CallModelRequest(
                prompt="test",
                requesting_agent_uuid=None,
                provider="ollama",
                privacy="local",
            ))

        assert outcome.failure is not None
        details = outcome.failure.details
        assert details["host_id"] == "ollama:local"
        assert details["privacy_class"] == "local"
        assert details["provider_kind"] == "ollama"


# =============================================================================
# Tests: Routing via detection
# =============================================================================

class TestFailureLogging:
    """A classified failure logs one warning line; only an unclassified one
    carries a traceback at ERROR."""

    @staticmethod
    async def _call_failing(side_effect):
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.side_effect = side_effect
        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            from src.mcp_handlers.support.model_inference import handle_call_model
            return _parse_text_content(await handle_call_model({"prompt": "test", "provider": "ollama"}))

    @pytest.mark.asyncio
    async def test_unreachable_provider_logs_one_warning_without_traceback(self, caplog):
        with caplog.at_level("WARNING", logger="src.mcp_handlers.support.model_inference"):
            parsed = await self._call_failing(Exception("Connection error."))
        assert parsed.get("error_code") == "MODEL_PROVIDER_UNAVAILABLE"
        records = [r for r in caplog.records if r.name == "src.mcp_handlers.support.model_inference"
                   and "Model inference failed" in r.getMessage()]
        assert [r.levelname for r in records] == ["WARNING"]
        assert records[0].exc_info is None
        assert "MODEL_PROVIDER_UNAVAILABLE" in records[0].getMessage()

    @pytest.mark.asyncio
    async def test_unclassified_failure_keeps_the_traceback(self, caplog):
        with caplog.at_level("WARNING", logger="src.mcp_handlers.support.model_inference"):
            parsed = await self._call_failing(Exception("something nobody anticipated"))
        assert parsed.get("error_code") == "INFERENCE_ERROR"
        records = [r for r in caplog.records if r.name == "src.mcp_handlers.support.model_inference"
                   and "Model inference failed" in r.getMessage()]
        assert [r.levelname for r in records] == ["ERROR"]
        assert records[0].exc_info is not None


class TestRoutingViaDetection:
    """Tests for routed_via field detection in response."""

    @pytest.mark.asyncio
    async def test_routed_via_ollama(self):
        """Detects ollama routing."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response()

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "test",
                "provider": "ollama",
            })

        parsed = _parse_text_content(result)
        assert parsed["routed_via"] == "ollama"

    @pytest.mark.asyncio
    async def test_routed_via_huggingface(self):
        """Detects huggingface routing."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response()

        env = {"HF_TOKEN": "test"}
        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance), \
             patch.dict("os.environ", env, clear=False):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "test",
                "provider": "hf",
                "privacy": "cloud",
            })

        parsed = _parse_text_content(result)
        assert parsed["routed_via"] == "huggingface"

    # Gemini provider and ngrok.ai gateway (routed_via="gemini-direct"/"ngrok.ai")
    # were removed. The "direct" routed_via fallback is retained as defensive
    # default but is unreachable through the supported provider set.


# =============================================================================
# Tests: No synthetic EISV update & route-level inference_call audit (#2484)
# =============================================================================

class TestInferenceAuditAndNoSyntheticUpdate:
    """#2484: call_model does not run monitor.process_update and logs inference_call."""

    @pytest.mark.asyncio
    async def test_call_model_does_not_mutate_monitor_and_logs_inference_call(self, monkeypatch):
        """When agent_id is provided, monitor.process_update is NOT called and
        one Postgres-only inference_call row is written with confidence=0.0."""
        import asyncio
        from src import audit_db, audit_log

        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response(
            content="SECRET-RESPONSE-TEXT", tokens=42, model="gemma4:latest"
        )

        mock_monitor = MagicMock()
        mock_mcp_server = MagicMock()
        mock_mcp_server.get_or_create_monitor.return_value = mock_monitor

        pg_entries = []

        async def _capture(entry, raw_hash=None):
            pg_entries.append(entry)
            return True

        monkeypatch.setattr(audit_db, "append_audit_event_async", _capture)
        log_file = audit_log.audit_logger.log_file
        offset = log_file.stat().st_size if log_file.exists() else 0

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance), \
             patch("src.mcp_handlers.shared.get_mcp_server", return_value=mock_mcp_server):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "SECRET-PROMPT-TEXT",
                "provider": "ollama",
                "agent_id": "test-agent-123",
            })

        pending = list(audit_log._inflight_pg_audit_tasks)
        if pending:
            await asyncio.gather(*pending)

        parsed = _parse_text_content(result)
        assert parsed["success"] is True
        # No synthetic governance update
        mock_mcp_server.get_or_create_monitor.assert_not_called()
        mock_monitor.process_update.assert_not_called()

        # Route-level audit row in Postgres only, confidence=0.0, no text
        if log_file.exists():
            with open(log_file) as fh:
                fh.seek(offset)
                assert "inference_call" not in fh.read()
        rows = [e for e in pg_entries if e["event_type"] == "inference_call"]
        assert len(rows) == 1
        row = rows[0]
        assert row["agent_id"] == "test-agent-123"
        assert row["confidence"] == 0.0
        serialized = json.dumps(row)
        assert "SECRET-PROMPT-TEXT" not in serialized
        assert "SECRET-RESPONSE-TEXT" not in serialized
        details = row["details"]
        assert details["schema"] == "unitares.inference_call.v1"
        assert details["tool"] == "call_model"
        assert details["status"] == "completed"
        assert details["privacy_class"] == "local"
        assert details["route"]["host_id"] == "ollama:local"
        assert details["route"]["model_used"] == "gemma4:latest"
        assert details["route"]["tokens_used"] == 42

    @pytest.mark.asyncio
    async def test_failed_call_model_logs_failed_inference_call_without_base_url(self, monkeypatch):
        """A failed provider call records status='failed' and route facts, never raw base_url."""
        import asyncio
        from src import audit_db, audit_log

        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.side_effect = ConnectionError(
            "Connection refused to SECRET-PROMPT-TEXT"
        )
        pg_entries = []

        async def _capture(entry, raw_hash=None):
            pg_entries.append(entry)
            return True

        monkeypatch.setattr(audit_db, "append_audit_event_async", _capture)

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "SECRET-PROMPT-TEXT",
                "provider": "ollama",
                "agent_id": "test-agent-123",
            })

        pending = list(audit_log._inflight_pg_audit_tasks)
        if pending:
            await asyncio.gather(*pending)

        parsed = _parse_text_content(result)
        assert parsed["success"] is False
        rows = [e for e in pg_entries if e["event_type"] == "inference_call"]
        assert len(rows) == 1
        details = rows[0]["details"]
        assert details["status"] == "failed"
        assert details["failure"]["code"] == "MODEL_PROVIDER_UNAVAILABLE"
        assert details["failure"]["execution_started"] is True
        assert details["route"]["host_id"] == "ollama:local"
        assert details["privacy_class"] == "local"
        assert "base_url" not in json.dumps(rows[0])
        assert "SECRET-PROMPT-TEXT" not in json.dumps(rows[0])

    @pytest.mark.asyncio
    async def test_audit_failure_non_blocking(self):
        """Audit logging failure does not block the response."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response()

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance), \
             patch("src.audit_log.audit_logger.log_inference_call", side_effect=RuntimeError("audit down")):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "test",
                "provider": "ollama",
                "agent_id": "test-agent-123",
            })

        parsed = _parse_text_content(result)
        assert parsed["success"] is True


# =============================================================================
# Tests: Provider routing - Qwen
# =============================================================================

class TestQwenRouting:
    """Tests for Qwen model routing.

    Qwen models route through HF (cloud) or Ollama (local).
    All HF tests must use privacy="cloud" to bypass the Ollama shortcut.
    """

    @pytest.mark.asyncio
    async def test_qwen_hf_prefix_routes_to_huggingface(self):
        """Model starting with Qwen/ auto-routes to HF."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response(
            model="Qwen/Qwen2.5-72B-Instruct:fastest"
        )

        env = {"HF_TOKEN": "hf_test_token"}
        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance) as mock_openai, \
             patch.dict("os.environ", env, clear=False):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Hello",
                "provider": "auto",
                "model": "Qwen/Qwen2.5-72B-Instruct",
                "privacy": "cloud",
            })

        call_kwargs = mock_openai.call_args[1]
        assert "router.huggingface.co" in call_kwargs["base_url"]

        parsed = _parse_text_content(result)
        assert parsed["success"] is True
        assert parsed["routed_via"] == "huggingface"

    @pytest.mark.asyncio
    async def test_qwen_shorthand_expands_to_full_model(self):
        """Bare 'qwen' expands to Qwen/Qwen2.5-72B-Instruct:fastest."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response(
            model="Qwen/Qwen2.5-72B-Instruct:fastest"
        )

        env = {"HF_TOKEN": "hf_test_token"}
        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance), \
             patch.dict("os.environ", env, clear=False):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Hello",
                "provider": "hf",
                "model": "qwen",
                "privacy": "cloud",
            })

        call_kwargs = mock_client_instance.chat.completions.create.call_args[1]
        assert call_kwargs["model"] == "Qwen/Qwen2.5-72B-Instruct:fastest"

    @pytest.mark.asyncio
    async def test_qwen25_shorthand_also_expands(self):
        """Bare 'qwen2.5' expands to full HF model ID."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response()

        env = {"HF_TOKEN": "hf_test_token"}
        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance), \
             patch.dict("os.environ", env, clear=False):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Hello",
                "provider": "hf",
                "model": "qwen2.5",
                "privacy": "cloud",
            })

        call_kwargs = mock_client_instance.chat.completions.create.call_args[1]
        assert call_kwargs["model"] == "Qwen/Qwen2.5-72B-Instruct:fastest"

    @pytest.mark.asyncio
    async def test_qwen_preserves_explicit_model_with_suffix(self):
        """Explicit Qwen model with :cheapest suffix is not modified."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response()

        env = {"HF_TOKEN": "hf_test_token"}
        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance), \
             patch.dict("os.environ", env, clear=False):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Hello",
                "provider": "hf",
                "model": "Qwen/Qwen2.5-72B-Instruct:cheapest",
                "privacy": "cloud",
            })

        call_kwargs = mock_client_instance.chat.completions.create.call_args[1]
        assert call_kwargs["model"] == "Qwen/Qwen2.5-72B-Instruct:cheapest"

    @pytest.mark.asyncio
    async def test_qwen_ollama_passes_model_through(self):
        """Qwen model with provider=ollama passes model name through to Ollama."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response(
            model="qwen2.5:14b"
        )

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Hello",
                "provider": "ollama",
                "model": "qwen2.5:14b",
            })

        call_kwargs = mock_client_instance.chat.completions.create.call_args[1]
        assert call_kwargs["model"] == "qwen2.5:14b"

        parsed = _parse_text_content(result)
        assert parsed["success"] is True
        assert parsed["routed_via"] == "ollama"

    @pytest.mark.asyncio
    async def test_qwen_energy_cost_free_tier(self):
        """Qwen models get free-tier energy cost (0.01)."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response(
            model="qwen2.5:14b"
        )

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Hello",
                "provider": "ollama",
                "model": "qwen2.5:14b",
            })

        parsed = _parse_text_content(result)
        assert parsed["energy_cost"] == 0.01


class TestAsyncInferenceLifetime:
    """Provider I/O stays cancellable and cannot outlive its wall-clock cap."""

    @pytest.mark.asyncio
    async def test_wall_clock_timeout_cancels_inflight_async_request(self):
        import asyncio
        import time

        from src.mcp_handlers.support import model_inference as mi

        cancelled = asyncio.Event()

        async def _hang(**kwargs):
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create = AsyncMock(
            side_effect=_hang
        )
        mock_client_instance.close = AsyncMock()
        request = mi.CallModelRequest(
            prompt="Hello",
            requesting_agent_uuid="resolved-agent",
            provider="ollama",
            timeout_s=0.02,
        )

        started = time.monotonic()
        with patch.object(mi, "OPENAI_AVAILABLE", True), patch.object(
            mi,
            "OpenAI",
            return_value=mock_client_instance,
        ):
            outcome = await mi.run_model_inference(request)
        elapsed = time.monotonic() - started

        assert outcome.ok is False
        assert outcome.failure is not None
        assert outcome.failure.code == "TIMEOUT"
        assert elapsed < 0.5
        assert cancelled.is_set(), "the in-flight provider coroutine survived"
        mock_client_instance.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_close_failure_cannot_replace_task_cancellation(self):
        import asyncio

        from src.mcp_handlers.support import model_inference as mi

        started = asyncio.Event()

        async def _hang(**kwargs):
            started.set()
            await asyncio.Event().wait()

        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create = AsyncMock(
            side_effect=_hang
        )
        mock_client_instance.close.side_effect = RuntimeError("close failed")
        request = mi.CallModelRequest(
            prompt="Hello",
            requesting_agent_uuid="resolved-agent",
            provider="ollama",
            timeout_s=30.0,
        )

        with patch.object(mi, "OPENAI_AVAILABLE", True), patch.object(
            mi,
            "OpenAI",
            return_value=mock_client_instance,
        ):
            task = asyncio.create_task(mi.run_model_inference(request))
            await asyncio.wait_for(started.wait(), timeout=0.5)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task


class TestCallModelTimeoutInvariant:
    """The 30s cap this tool shipped with sat BELOW the latency of the only
    model it routes to by default. Same drift shape as #1442 (dialectic), so
    the same remedy: lock the ORDERING against the measured budget rather than
    re-asserting a constant that the next retune would silently invalidate.
    """

    def test_cap_clears_the_local_reviewer_budget(self):
        from src.mcp_handlers.support.model_inference import handle_call_model
        from src.mcp_handlers.support.llm_delegation import _reviewer_timeout

        # Both lanes call the SAME local model via the same registry; the
        # reviewer budget is the measured floor (gemma4 43-70s warm). call_model
        # additionally absorbs cold model loads, so it can never be the tighter
        # of the two — that is exactly the state that produced 731 timeouts.
        assert handle_call_model._mcp_timeout >= _reviewer_timeout()

    def test_cap_absorbs_a_cold_model_load(self):
        from src.mcp_handlers.support.model_inference import handle_call_model

        # Live incident 2026-07-28: Ollama cold-loading gemma4 held the call
        # for 2-3 minutes. A cap under that cannot distinguish "model is
        # loading" from "model is wedged", and reports the former as the latter.
        assert handle_call_model._mcp_timeout >= 180.0

    def test_env_override_rejects_junk_instead_of_crashing_import(self):
        import importlib
        from src.mcp_handlers.support import model_inference as mi

        for bad in ("not-a-number", "0", "-5"):
            with patch.dict(os.environ, {"UNITARES_CALL_MODEL_TIMEOUT": bad}):
                assert mi._call_model_timeout() == 240.0, (
                    f"{bad!r} should fall back to the default, not propagate"
                )

    def test_env_override_applies_when_valid(self):
        from src.mcp_handlers.support import model_inference as mi

        with patch.dict(os.environ, {"UNITARES_CALL_MODEL_TIMEOUT": "90"}):
            assert mi._call_model_timeout() == 90.0


# =============================================================================
# Tests: provider vs privacy precedence
# =============================================================================

class TestProviderPrivacyPrecedence:
    """An unstated privacy is a default; an explicit one is a policy floor.

    Before this distinction existed, `privacy` was materialised as the literal
    string "local" whether or not the caller said so, and the routing chain
    tested `privacy == "local"` first. provider="hf" therefore reached Ollama,
    404'd on a Hugging Face model id, and recovered with "run `ollama pull
    Qwen/...`". It failed confidently rather than loudly, which is why it
    survived: the suite was written around it.
    """

    @pytest.mark.asyncio
    async def test_explicit_provider_hf_beats_unstated_privacy(self):
        """provider=hf with no privacy given reaches HF, not Ollama."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response(
            content="hf response", model="Qwen/Qwen2.5-72B-Instruct"
        )

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance) as mock_openai, \
             patch.dict(os.environ, {"HF_TOKEN": "hf_test_token"}):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Hello",
                "provider": "hf",
                "model": "Qwen/Qwen2.5-72B-Instruct",
            })

        assert "router.huggingface.co" in mock_openai.call_args[1]["base_url"]
        parsed = _parse_text_content(result)
        assert parsed["success"] is True
        assert parsed["routed_via"] == "huggingface"

    @pytest.mark.asyncio
    async def test_explicit_privacy_local_still_wins_over_provider_hf(self):
        """An explicitly requested local privacy is never weakened — it refuses.

        Silently honouring provider='hf' here would leak the prompt off-host
        against a stated policy, and silently honouring privacy='local' is the
        original bug. The only honest answer to a contradiction is to name it.
        """
        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Hello",
                "provider": "hf",
                "privacy": "local",
            })

        parsed = _parse_text_content(result)
        assert parsed["success"] is False
        assert parsed["error_code"] == "PROVIDER_PRIVACY_CONFLICT"
        # The recovery must offer both ways out, not just the permissive one.
        action = parsed["recovery"]["action"]
        assert "privacy='cloud'" in action
        assert "provider='hf'" in action

    @pytest.mark.asyncio
    async def test_hf_model_id_under_auto_provider_reaches_hf(self):
        """An HF-shaped model id names the lane as clearly as the provider does."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response(
            content="hf response", model="deepseek-ai/DeepSeek-R1"
        )

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance) as mock_openai, \
             patch.dict(os.environ, {"HF_TOKEN": "hf_test_token"}):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({
                "prompt": "Hello",
                "model": "deepseek-ai/DeepSeek-R1",
            })

        assert "router.huggingface.co" in mock_openai.call_args[1]["base_url"]
        assert _parse_text_content(result)["routed_via"] == "huggingface"

    @pytest.mark.asyncio
    async def test_bare_call_still_defaults_to_local(self):
        """Nothing stated at all keeps the pre-existing local default."""
        mock_client_instance = MagicMock()
        mock_client_instance.chat.completions.create.return_value = _make_mock_response(
            content="ollama response", model="llama3:70b"
        )

        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=mock_client_instance) as mock_openai:
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({"prompt": "Hello"})

        assert "localhost:11434" in mock_openai.call_args[1]["base_url"]
        assert _parse_text_content(result)["routed_via"] == "ollama"

    def test_hf_model_prefix_helper_matches_the_documented_shapes(self):
        from src.mcp_handlers.support.model_inference import _is_hf_model_id

        assert _is_hf_model_id("deepseek-ai/DeepSeek-R1")
        assert _is_hf_model_id("Qwen/Qwen2.5-72B-Instruct")
        assert _is_hf_model_id("qwen/qwen-2.5-72b-instruct")
        assert _is_hf_model_id("hf:some/model")
        assert _is_hf_model_id("openai/gpt-oss-120b")
        # Ollama tags must not be mistaken for HF ids.
        assert not _is_hf_model_id("gemma4:latest")
        assert not _is_hf_model_id("llama3:70b")
        assert not _is_hf_model_id("auto")


class TestHostsFileSwitch:
    """``enabled: false`` in the operator's hosts file stops the two HTTP hosts."""

    @pytest.fixture
    def hosts_file(self, monkeypatch, tmp_path):
        from src import inference_config

        def write(text: str) -> None:
            path = tmp_path / "hosts.yaml"
            path.write_text(text)
            path.chmod(0o600)
            monkeypatch.setenv(inference_config.HOSTS_FILE_ENV, str(path))
            inference_config._cache.update(key=None, result=None)

        monkeypatch.setenv("HF_TOKEN", "hf_test_token")
        yield write
        inference_config._cache.update(key=None, result=None)

    async def _call(self, ollama_up: bool, **arguments):
        client = MagicMock()
        client.chat.completions.create.return_value = _make_mock_response()
        sock = MagicMock()
        sock.connect_ex.return_value = 0 if ollama_up else 1
        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch("src.mcp_handlers.support.model_inference.OpenAI", return_value=client), \
             patch("src.mcp_handlers.support.inference_registry.served_models", return_value=None), \
             patch("socket.socket", return_value=sock):
            from src.mcp_handlers.support.model_inference import handle_call_model
            result = await handle_call_model({"prompt": "Hello", **arguments})
        return _parse_text_content(result), client.chat.completions.create

    OFF_HF = "version: 1\nhosts:\n  hf:router: { enabled: false }\n"
    OFF_LOCAL = "version: 1\nhosts:\n  ollama:local: { enabled: false }\n"
    BROKEN = "version: 1\njobs:\n  summarize: { prefer: ['ollama:local'] }\n"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("text,phrase", [(OFF_HF, "switched off"), (BROKEN, "does not load")])
    @pytest.mark.parametrize("arguments", [
        {"provider": "hf", "privacy": "cloud"},
        {"host_id": "hf:router"},
        {"provider": "auto", "privacy": "cloud", "model": "deepseek-ai/DeepSeek-V2"},
        {"provider": "auto", "privacy": "cloud", "model": "auto"},
    ])
    async def test_no_route_reaches_hugging_face(self, hosts_file, text, phrase, arguments):
        hosts_file(text)
        parsed, create = await self._call(False, **arguments)
        create.assert_not_called()
        assert parsed["success"] is False
        assert parsed["error_code"] == "INFERENCE_HOST_UNAVAILABLE"
        assert phrase in parsed["error"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("text", [OFF_HF, BROKEN])
    async def test_the_local_model_still_answers(self, hosts_file, text):
        hosts_file(text)
        parsed, create = await self._call(True, provider="auto", privacy="cloud", model="auto")
        assert parsed["success"] is True
        assert parsed["routed_via"] == "ollama"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("arguments", [
        {"provider": "ollama", "privacy": "cloud"}, {"provider": "auto", "privacy": "cloud"},
    ])
    async def test_a_broken_file_stops_an_external_endpoint(self, hosts_file, monkeypatch, arguments):
        monkeypatch.setenv("UNITARES_MODEL_BASE_URL", "https://models.example.com/v1")
        for name in ("UNITARES_MODEL_PRIVACY", "UNITARES_MODEL_LOCAL_HOSTS", "HF_TOKEN"):
            monkeypatch.delenv(name, raising=False)
        hosts_file(self.BROKEN)
        parsed, create = await self._call(True, **arguments)
        create.assert_not_called()
        assert parsed["error_code"] == "INFERENCE_HOST_UNAVAILABLE"

    def test_discovery_does_not_quote_the_load_error(self, hosts_file, tmp_path):
        from src.mcp_handlers.support.inference_registry import get_inference_host

        hosts_file(self.BROKEN)
        notes = get_inference_host("hf:router")["notes"]
        assert notes.startswith("Not callable: the inference hosts file does not load")
        assert str(tmp_path) not in notes and "summarize" not in notes

    @pytest.mark.asyncio
    @pytest.mark.parametrize("arguments", [
        {}, {"provider": "ollama"}, {"host_id": "ollama:local"}, {"privacy": "local"},
    ])
    async def test_a_switched_off_local_host_is_not_called(self, hosts_file, arguments):
        """A local request is refused, never moved to Hugging Face."""
        hosts_file(self.OFF_LOCAL)
        parsed, create = await self._call(True, **arguments)
        create.assert_not_called()
        assert parsed["error_code"] == "INFERENCE_HOST_UNAVAILABLE"
        assert "ollama:local is switched off" in parsed["error"]

    @pytest.mark.asyncio
    async def test_auto_with_cloud_allowed_skips_a_switched_off_local_host(self, hosts_file):
        hosts_file(self.OFF_LOCAL)
        parsed, _ = await self._call(True, provider="auto", privacy="cloud", model="auto")
        assert parsed["success"] is True
        assert parsed["routed_via"] == "huggingface"

    def test_a_switched_off_local_host_is_not_contacted(self, hosts_file):
        """Discovery must not probe it or list its models."""
        from src.mcp_handlers.support import inference_registry as registry

        hosts_file(self.OFF_LOCAL)
        with patch.object(registry, "_probe_ollama_socket") as probe, \
             patch.object(registry, "served_models") as served:
            host = registry.get_inference_host("ollama:local")
            registry.list_inference_hosts()
        probe.assert_not_called()
        served.assert_not_called()
        assert host["available"] is False
        assert host["models"] == []

    def test_discovery_shows_a_stopped_host_as_unavailable(self, hosts_file):
        from src.mcp_handlers.support.inference_registry import get_inference_host

        hosts_file(self.OFF_HF)
        host = get_inference_host("hf:router")
        assert host["available"] is False
        assert host["notes"].startswith("Not callable: hf:router is switched off")

    @pytest.mark.asyncio
    async def test_consult_does_not_ask_a_switched_off_host_for_its_models(self, hosts_file):
        from src.mcp_handlers.support import consultation

        hosts_file(self.OFF_LOCAL)
        request = consultation.ConsultRequest(
            brief="b", requester_uuid="11111111-1111-1111-1111-111111111111", model="gemma4:latest")
        with patch("src.mcp_handlers.support.model_inference.OPENAI_AVAILABLE", True), \
             patch.object(consultation, "served_models") as served:
            outcome = await consultation._run_standard(request, "p", force_local=True)
        served.assert_not_called()
        assert outcome.failure.code == "INFERENCE_HOST_UNAVAILABLE"
        assert "hosts file stops this host" in consultation._recovery_for_upstream(outcome.failure, lane="standard")
