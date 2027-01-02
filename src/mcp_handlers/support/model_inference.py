"""
Model Inference Tool - Free/low-cost LLM access for agents.

Supports two providers:
- Ollama (local, free) — default when privacy="local"
- Hugging Face Inference Providers (free tier, OpenAI-compatible) — requires
  HF_TOKEN

Agents call models for reasoning, generation, or analysis.
Direct calls are recorded in audit.events (event_type="inference_call")
without running a synthetic governance update on caller EISV state (#2484).
"""

from typing import Dict, Any, Sequence
from mcp.types import TextContent
import asyncio
from dataclasses import dataclass
import inspect
import os
import time
import weakref

from ..utils import success_response, error_response, require_argument
from ..decorators import mcp_tool
from . import host_availability
from .inference_registry import (
    _ollama_available,
    get_inference_host,
    host_for_routed_provider,
    inference_extensions,
    list_inference_hosts,
    sha256_text as _sha256_text,
)
from src.local_inference_env import (
    DEFAULT_OLLAMA_BASE,
    display_url,
    redact_url_credentials,
    is_ollama_endpoint,
    ollama_base_url,
    normalize_ollama_base,
    no_redirect_http_client,
    ENDPOINT_NOT_LOCAL,
    classify_endpoint,
    local_refusal_message,
    model_base_url,
    MODEL_NOT_CONFIGURED,
    model_not_configured_message,
    resolve_local_model,
)
from src import inference_config
from src.logging_utils import get_logger
from src.mcp_handlers.context import get_context_resolved_agent_id
from .inference_outcome import InferenceOutcome, record_inference_call
logger = get_logger(__name__)

_HF_COOLDOWN_CLEAR_BUDGET_S = host_availability.REDIS_TIMEOUT_S
_deferred_cooldown_tasks: set[asyncio.Task] = set()
_inflight_hf_clears: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, tuple[asyncio.Task, int]]" = (
    weakref.WeakKeyDictionary()
)


def _on_hf_clear_done(task: asyncio.Task) -> None:
    _deferred_cooldown_tasks.discard(task)
    try:
        loop = task.get_loop()
        entry = _inflight_hf_clears.get(loop)
        if entry is not None and entry[0] is task:
            _inflight_hf_clears.pop(loop, None)
    except Exception:
        pass
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.warning("Deferred HF cooldown clear failed: %r", exc)


async def _clear_hf_cooldown_bounded(
    budget_s: float | None = None,
) -> bool:
    """Await ``host_availability.clear_async('hf:router')`` up to ``budget_s``.

    Single-flight coalesced per event loop and failure epoch
    (``host_availability.record_epoch('hf:router')``): redundant clears within
    the same epoch join the existing clear task so a PostgreSQL hang cannot
    build an unbounded backlog, while a success observed after a queued
    ``record_unavailable_async`` sees a newer epoch and queues its own clear
    behind that failure. Matches the pre-PostgreSQL inline budget (1s) without
    cancelling the underlying clear on slow/hung DB or lock contention.
    Returns True if the clear finished within ``budget_s``, False if deferred.
    """
    budget = _HF_COOLDOWN_CLEAR_BUDGET_S if budget_s is None else budget_s
    loop = asyncio.get_running_loop()
    epoch = host_availability.record_epoch("hf:router")
    entry = _inflight_hf_clears.get(loop)
    if entry is None or entry[0].done() or entry[1] != epoch:
        task = asyncio.ensure_future(
            host_availability.clear_async("hf:router", expected_epoch=epoch)
        )
        _inflight_hf_clears[loop] = (task, epoch)
        task.add_done_callback(_on_hf_clear_done)
    else:
        task = entry[0]
    try:
        await asyncio.wait_for(asyncio.shield(task), timeout=max(0.0, budget))
        return True
    except asyncio.CancelledError:
        if not task.done():
            _deferred_cooldown_tasks.add(task)
        raise
    except TimeoutError:
        if task.done() and not task.cancelled():
            exc = task.exception()
            if exc is not None:
                logger.warning("HF cooldown clear failed: %r", exc)
            return True
        _deferred_cooldown_tasks.add(task)
        logger.debug(
            "[HOST_COOLDOWN] hf:router cooldown clear exceeded %.1fs inline budget; "
            "continuing in background",
            budget,
        )
        return False
    except Exception as exc:  # noqa: BLE001 — bookkeeping is best-effort
        logger.warning("HF cooldown clear failed: %r", exc)
        return True

# Check if OpenAI SDK available (Ollama and HF Inference Providers expose
# OpenAI-compatible APIs that this client speaks). Keep the historical
# module-level ``OpenAI`` patch seam, but point it at the async client: the
# network request must remain cancellable by the facade's wall-clock deadline.
try:
    from openai import AsyncOpenAI

    OpenAI = AsyncOpenAI
    OPENAI_AVAILABLE = True
except ImportError:
    OPENAI_AVAILABLE = False


@dataclass(frozen=True, slots=True)
class CallModelRequest:
    """Validated input to the standard advisory inference service."""

    prompt: str
    requesting_agent_uuid: str | None
    model: str = "auto"
    provider: str = "auto"
    host_id: str | None = None
    task_type: str = "reasoning"
    max_tokens: int = 2048
    temperature: float = 0.7
    # None means "caller said nothing". It is NOT the same as an explicit
    # privacy="local": an explicit local is a policy floor that must never be
    # weakened, while an unstated one is only a default and must not silently
    # override an explicit provider. Collapsing the two is what made
    # provider="hf" route to Ollama and 404.
    privacy: str | None = None
    timeout_s: float = 235.0


# Model-id shapes that only exist on the Hugging Face side. Kept in one place so
# the routing test and the branch that acts on it cannot drift apart.
_HF_MODEL_PREFIXES = ("deepseek-ai/", "openai/gpt-oss", "hf:", "Qwen/", "qwen/")


def _is_hf_model_id(model: str) -> bool:
    """True when the model id itself names the Hugging Face lane."""
    return model.startswith(_HF_MODEL_PREFIXES)


# Tools that take a ``host_id``. A tool added here must also be accepted in some host's
# ``accepts_host_id_from``, or it can never be recommended. Only registered
# public tools belong here: the pruned call_model name must never be
# recommended, because following the recommendation now gets tool-not-found.
_HOST_ID_ACCEPTING_TOOLS = ("delegate_inference", "consult")

_ROUTING_PRECEDENCE_NOTE = (
    "Per-host reachability is the host's own accepts_host_id_from. "
    "invocation.tool is a compatibility-only default and is NOT host-specific "
    "(tool_authoritative=false); describe_inference_host adds "
    "invocation.recommended_tool for the host it names."
)


def _recommended_tool(host: Dict[str, Any] | None) -> str | None:
    """The non-deprecated tool that will actually accept THIS host's ``host_id``.

    Derived from the host's own ``accepts_host_id_from`` rather than maintained
    beside it, so the recommendation cannot drift from the reachability rule it
    claims to summarize. Prefers the first non-deprecated tool (``consult``) so
    discovery does not steer callers at deprecated raw lanes (``call_model`` or
    ``delegate_inference``), falling back to the first accepted tool if all are
    deprecated.

    Returns None when the caller named no host (the list read) or when nothing
    the host accepts is a tool that takes a host_id — never a guess.
    """
    if not host:
        return None
    accepted = host.get("accepts_host_id_from")
    if not isinstance(accepted, (list, tuple)):
        return None
    from ..decorators import is_tool_deprecated

    valid = [str(tool) for tool in accepted if str(tool) in _HOST_ID_ACCEPTING_TOOLS]
    if not valid:
        return None
    for tool in valid:
        if not is_tool_deprecated(tool):
            return tool
    return valid[0]


def _invocation_gate(host: Dict[str, Any] | None = None) -> Dict[str, Any]:
    """Disclose inference-call identity gates on the two discovery reads.

    Both discovery tools serve ``pre_onboard``; ``call_model`` does not. So an
    unbound caller can enumerate every host and then fail on all of them — the
    same discoverable-but-not-usable shape that ``accepts_host_id_from`` exists
    to kill, one level up. The gate itself is worth keeping: model calls are
    attributed in ``audit.events`` and return caller-bound evidence. What is
    not worth keeping is finding out only at the call.

    Derived from the decorator rather than restated, so relaxing or tightening
    the gate cannot leave this text behind claiming the old rule.

    ``host`` names the single host being described, and is None for the list
    read. The scalar ``tool`` stayed "call_model" for every host long after the
    adapters moved to ``delegate_inference``, so a caller that followed it was
    sent to the one tool guaranteed to reject a Claude, Codex, Antigravity, Hermes, Muse, Grok or OpenCode host — exactly
    the shape the paragraph above says this block exists to prevent, reproduced
    inside it. The scalar cannot be made host-correct and kept compatible with
    a client that requires it to equal "call_model"; those are contradictory.
    So it is preserved verbatim, marked non-authoritative, and the host-correct
    answer is added alongside it as ``recommended_tool``.
    """
    from ..decorators import get_call_identity_requirement

    delegate_requirement = get_call_identity_requirement("delegate_inference", {})
    consult_requirement = get_call_identity_requirement("consult", {})
    gate: Dict[str, Any] = {
        # Point the scalar at consult now that call_model is pruned (4.0.0),
        # while keeping tool_authoritative=False and recommended_tool for
        # per-host routing clarity.
        "tool": "consult",
        # Says out loud what the scalar above is: a frozen default, not a
        # routing answer. Without this a caller cannot tell the two apart.
        "tool_authoritative": False,
        "routing_precedence": _ROUTING_PRECEDENCE_NOTE,
        "requires_identity": consult_requirement,
        "tools": {
            "delegate_inference": {"requires_identity": delegate_requirement},
            "consult": {"requires_identity": consult_requirement},
        },
    }
    recommended = _recommended_tool(host)
    if recommended:
        gate["recommended_tool"] = recommended
    if "required" in {
        delegate_requirement,
        consult_requirement,
    }:
        gate["note"] = (
            "Listing hosts serves unbound callers; calling one does not. "
            "Bind first with start_session(force_new=true) — inference calls "
            "are attributed in audit.events and returned as caller-bound evidence."
        )
    return gate


@mcp_tool("list_inference_hosts", timeout=5.0, requires_identity="pre_onboard")
async def handle_list_inference_hosts(arguments: Dict[str, Any]) -> Sequence[TextContent]:
    """List configured inference hosts, with explicit opt-in to the full inventory."""
    include_unconfigured = arguments.get("include_unconfigured", False)
    if isinstance(include_unconfigured, str):
        include_unconfigured = include_unconfigured.strip().lower() not in (
            "0", "false", "no",
        )
    provider_kind = arguments.get("provider_kind")
    # list_inference_hosts() runs a blocking Ollama socket probe; offload it off
    # the event loop so this unauthenticated pre_onboard read can't stall the
    # anyio task group (see CLAUDE.md "Substrate Tax" + the cached probe).
    hosts = await asyncio.to_thread(
        list_inference_hosts,
        include_unconfigured=bool(include_unconfigured),
        provider_kind=provider_kind,
    )
    return success_response({
        "success": True,
        "schema": "unitares.inference_hosts.v0",
        "hosts": hosts,
        "count": len(hosts),
        "extensions": inference_extensions(),
        "invocation": _invocation_gate(),
    }, agent_id=arguments.get("agent_id"), arguments=arguments)


@mcp_tool("describe_inference_host", timeout=5.0, requires_identity="pre_onboard")
async def handle_describe_inference_host(arguments: Dict[str, Any]) -> Sequence[TextContent]:
    """Describe one inference host by host_id."""
    host_id, error = require_argument(arguments, "host_id")
    if error:
        return [error]

    # get_inference_host() runs a blocking Ollama socket probe; offload it (same
    # reasoning as list_inference_hosts above — unauthenticated pre_onboard read).
    host = await asyncio.to_thread(get_inference_host, str(host_id))
    if host is None:
        return [error_response(
            f"Inference host '{host_id}' is not registered",
            error_code="INFERENCE_HOST_NOT_FOUND",
            error_category="validation_error",
            recovery={
                "action": "Call list_inference_hosts to see registered hosts",
                "related_tools": ["list_inference_hosts"],
            },
        )]

    return success_response({
        "success": True,
        "schema": "unitares.inference_host.v0",
        "host": host,
        "invocation": _invocation_gate(host),
    }, agent_id=arguments.get("agent_id"), arguments=arguments)


def _call_model_timeout(default: float = 240.0) -> float:
    """Wall-clock budget for one call_model round-trip. The 30s this tool
    shipped with on 2026-01-13 was never tuned against a real local model:
    gemma4 measures 43-70s warm (see llm_delegation._reviewer_timeout) and
    2-3 minutes cold-loading, so a cold call could not fit inside the cap
    even in principle. Until 2026-07-28 the mismatch was masked — the sync
    OpenAI client blocked the event loop, which disarmed the asyncio.wait_for
    timer that was supposed to fire. Moving that call to an executor thread
    (below) armed the timer, and the cap then began cutting local inference
    off at exactly 30.00s: 731 of the 786 mcp_handler_timeout events in the
    30 days to 2026-08-23 were this tool, every one of them landing within
    15ms of the cap. 240s matches the delegated-inference lane's default
    (support/delegated_inference.py) so the two inference paths cannot drift
    apart. Tunable via UNITARES_CALL_MODEL_TIMEOUT."""
    raw = os.getenv("UNITARES_CALL_MODEL_TIMEOUT")
    if raw:
        try:
            parsed = float(raw)
        except ValueError:
            logger.warning(
                "UNITARES_CALL_MODEL_TIMEOUT=%r is not a number; "
                "falling back to %ss", raw, default,
            )
            return default
        if parsed <= 0:
            logger.warning(
                "UNITARES_CALL_MODEL_TIMEOUT=%r is not positive; "
                "falling back to %ss", raw, default,
            )
            return default
        return parsed
    return default


def _provider_timeout_s() -> float:
    """End the provider request before the public tool deadline.

    Provider timeout values are phase budgets in HTTPX, not an aggregate
    deadline. ``run_model_inference`` therefore also wraps the cancellable
    async request in ``asyncio.timeout``; this shorter budget leaves cleanup
    margin for the MCP wrapper.
    """
    return max(1.0, _call_model_timeout() - 5.0)


def _configured_endpoint_is_ollama() -> bool:
    """Whether Ollama-specific recovery advice applies to the configured endpoint:
    it answered like Ollama, or it is the default Ollama address (a fresh
    install whose Ollama is simply not running yet)."""
    return (
        normalize_ollama_base(ollama_base_url()) == DEFAULT_OLLAMA_BASE
        or is_ollama_endpoint()
    )


def _endpoint_not_local_outcome(endpoint, privacy: str) -> InferenceOutcome:
    """The refusal for a local request whose configured endpoint is external."""
    return InferenceOutcome.failed(
        local_refusal_message(endpoint),
        code=ENDPOINT_NOT_LOCAL,
        category="validation_error",
        details={"privacy": privacy, "endpoint_privacy": endpoint.privacy},
        recovery={
            "action": (
                "The configured model endpoint is not on a network the "
                "server treats as the operator's. Pass privacy='auto' "
                "or 'cloud' to allow it, or reclassify the endpoint "
                "with UNITARES_TRUSTED_NETWORKS (an address), "
                "UNITARES_MODEL_LOCAL_HOSTS (a hostname) or "
                "UNITARES_MODEL_PRIVACY=local."
            ),
            "related_tools": ["list_inference_hosts"],
        },
    )


def _model_not_configured_outcome() -> InferenceOutcome:
    """The refusal for a local-route request when no model is named."""
    return InferenceOutcome.failed(
        model_not_configured_message(),
        code=MODEL_NOT_CONFIGURED,
        category="system_error",
        recovery={
            "action": (
                "Have the operator set UNITARES_MODEL_ID to a model the configured "
                "endpoint serves (`unitares model` lists them), or pass model "
                "explicitly."
            ),
            "related_tools": ["list_inference_hosts"],
        },
    )


def _hf_cooldown_failure(cooling: dict[str, Any]) -> InferenceOutcome:
    return InferenceOutcome.failed(
        f"Inference host 'hf:router' is cooling down after a {cooling['reason']} "
        f"failure until {cooling['retry_after']}",
        code="INFERENCE_HOST_UNAVAILABLE",
        category="system_error",
        details={
            "host_id": "hf:router",
            "provider_kind": "hf",
            "privacy_class": "external_cloud",
            "provider_unavailable": cooling,
            "dispatch_phase": "preflight",
        },
        recovery={
            "action": f"Use local inference or retry after {cooling['retry_after']}; "
            "the next call after that re-checks the provider.",
            "related_tools": ["list_inference_hosts"],
        },
    )


def _switched_off_outcome(host_id: str) -> InferenceOutcome | None:
    """The refusal when the operator's inference hosts file stops this host."""
    why = inference_config.host_switched_off(host_id)
    if why is None:
        return None
    return InferenceOutcome.failed(
        f"Not sent: {why}",
        code="INFERENCE_HOST_UNAVAILABLE",
        category="system_error",
        details={
            "host_id": host_id,
            "reason": "stopped_by_hosts_file",
            "dispatch_phase": "preflight",
        },
        recovery={
            "action": (
                "Use another host, or have the operator change "
                "UNITARES_INFERENCE_HOSTS_FILE."
            ),
            "related_tools": ["list_inference_hosts"],
        },
    )


async def run_model_inference(request: CallModelRequest) -> InferenceOutcome:
    """Run one standard advisory inference without an MCP response envelope."""
    if not OPENAI_AVAILABLE:
        return InferenceOutcome.failed(
            "OpenAI SDK required for model inference. Install with: pip install openai",
            code="DEPENDENCY_MISSING",
            category="system_error",
            recovery={
                "action": "Install OpenAI SDK",
                "related_tools": ["health_check"],
                "workflow": [
                    "1. Install: pip install openai",
                    "2. Restart MCP server",
                    "3. Retry consult tool"
                ]
            }
        )

    prompt = request.prompt
    model = request.model
    task_type = request.task_type
    max_tokens = request.max_tokens
    temperature = request.temperature
    privacy = request.privacy
    provider = request.provider
    host_id = request.host_id

    if host_id == "ollama:local":
        # This host id forces privacy='local' below. Classify from the URL
        # before get_inference_host(), whose availability probe would open a
        # connection to the endpoint: a local request contacts nothing
        # external, not even to learn it is up.
        requested_endpoint = classify_endpoint(model_base_url())
        if not requested_endpoint.is_local:
            return _endpoint_not_local_outcome(requested_endpoint, "local")

    if host_id:
        host = await asyncio.to_thread(get_inference_host, str(host_id))
        if host is None:
            return InferenceOutcome.failed(
                f"Inference host '{host_id}' is not registered",
                code="INFERENCE_HOST_NOT_FOUND",
                category="validation_error",
                recovery={
                    "action": "Call list_inference_hosts to see registered hosts",
                    "related_tools": ["list_inference_hosts"],
                },
            )
        # Reachability is checked BEFORE availability on purpose. A host that
        # nothing routes to stays unreachable no matter how configured it is, so
        # reporting it as "not available" would send the caller off to enable a
        # flag that cannot help. Say the true thing first.
        if str(host.get("provider_kind") or "").endswith("_host_adapter"):
            return InferenceOutcome.failed(
                f"Inference host '{host_id}' is registered but not reachable from consult",
                code="INFERENCE_HOST_UNREACHABLE",
                category="validation_error",
                details={"host": host, "accepts_host_id_from": host.get("accepts_host_id_from") or []},
                recovery={
                    "action": (
                        "Pick a host whose accepts_host_id_from includes consult. "
                        "The Claude, Codex, Antigravity, Hermes, Muse, Grok and OpenCode strong-model hosts run through "
                        "consult(effort='thorough') or delegate_inference."
                    ),
                    "related_tools": ["list_inference_hosts", "delegate_inference"],
                },
            )
        switched_off = _switched_off_outcome(str(host_id))
        if switched_off is not None:
            return switched_off
        if not host.get("configured") or not host.get("available"):
            if host_id == "hf:router" and host.get("configured") and host.get("cooldown"):
                return _hf_cooldown_failure(host["cooldown"])
            return InferenceOutcome.failed(
                f"Inference host '{host_id}' is not available",
                code="INFERENCE_HOST_UNAVAILABLE",
                category="system_error",
                details={"host": host},
                recovery={
                    "action": "Choose an available host or configure the requested adapter",
                    "related_tools": ["list_inference_hosts", "describe_inference_host"],
                },
            )
        provider_kind = host.get("provider_kind")
        if provider_kind == "ollama":
            provider = "ollama"
            privacy = "local"
        elif provider_kind == "hf":
            provider = "hf"
            privacy = "cloud"
        else:
            # Reachable per the registry but this handler has no branch for it —
            # a registry/handler drift, not an agent error.
            return InferenceOutcome.failed(
                f"Inference host '{host_id}' uses unsupported provider kind '{provider_kind}'",
                code="INFERENCE_HOST_UNSUPPORTED",
                category="system_error",
                details={"host": host},
                recovery={
                    "action": (
                        "Registry drift: the host claims consult reachability but "
                        "consult has no route for this provider_kind. Use an "
                        "ollama or hf host and report the drift."
                    ),
                    "related_tools": ["list_inference_hosts"],
                },
            )
    
    # `privacy is None` means the caller said nothing, and that is the only way to
    # tell an unstated default from an explicit privacy="local". The distinction is
    # load-bearing: an explicit local is a policy floor that must never be weakened,
    # but a default must not silently outrank an explicit provider. Collapsing the
    # two sent provider="hf" to Ollama, which then 404'd with a recovery hint
    # advising `ollama pull` on a Hugging Face model id.
    privacy_stated = privacy is not None
    privacy = privacy or "local"

    # An HF model id under provider="auto" requests the HF lane as plainly as
    # naming the provider does.
    # An explicit privacy="local" outranks that inference: the id stays a model
    # name for the local endpoint (vLLM and others serve HF-style ids), and the
    # prompt never reaches the external lane the id happens to resemble.
    explicit_local = privacy_stated and privacy == "local"
    wants_hf = provider == "hf" or (
        provider == "auto" and _is_hf_model_id(model) and not explicit_local
    )

    if privacy_stated and privacy == "local" and provider == "hf":
        return InferenceOutcome.failed(
            "provider='hf' conflicts with privacy='local'",
            code="PROVIDER_PRIVACY_CONFLICT",
            category="validation_error",
            details={"provider": provider, "privacy": privacy},
            recovery={
                "action": (
                    "Hugging Face is external, so this asks to stay local and to "
                    "leave at the same time. Drop provider='hf' to stay local, or "
                    "pass privacy='cloud' (or 'auto') to allow external "
                    "processing. Privacy is never weakened implicitly."
                ),
                "related_tools": ["list_inference_hosts", "describe_inference_host"],
            },
        )

    # Set on the local route: where the configured endpoint sits (from its URL).
    local_endpoint = None

    # The operator's hosts file can stop either host. Checked here for a route
    # already decided; auto routing below checks each host as it considers it.
    if provider == "ollama" or (privacy == "local" and not wants_hf) or wants_hf:
        switched_off = _switched_off_outcome("hf:router" if wants_hf else "ollama:local")
        if switched_off is not None:
            return switched_off

    # Privacy routing: local unless the caller asked for a lane that is not.
    if provider == "ollama" or (privacy == "local" and not wants_hf):
        # Route to Ollama (local). Model names pass through verbatim so
        # callers get a clean 404 if the model isn't pulled — no silent
        # aliasing to a model that may also be absent.
        base_url = model_base_url()  # OpenAI-compatible base, /v1 included
        # Classified on every use of the local route, not only under
        # privacy='local': the inference record reports where the prompt went.
        local_endpoint = classify_endpoint(base_url)
        if privacy == "local":
            # privacy='local' (stated or defaulted) is a promise about where the
            # prompt goes. Checked from the URL alone, before any request.
            if not local_endpoint.is_local:
                return _endpoint_not_local_outcome(local_endpoint, privacy)
        if model == "auto":
            # The configured default, else the endpoint's only served model.
            model = await asyncio.to_thread(resolve_local_model)
        api_key = "ollama"  # Dummy key - Ollama ignores it but OpenAI SDK requires non-None
        provider = "ollama"
        logger.info(f"Privacy mode: local - routing to Ollama with model {model}")
    elif wants_hf:
        # Hugging Face Inference Providers (free tier, OpenAI-compatible)
        base_url = "https://router.huggingface.co/v1"
        api_key = os.getenv("HF_TOKEN") or os.getenv("HUGGINGFACE_TOKEN")
        if not api_key:
            return InferenceOutcome.failed(
                "HF_TOKEN or HUGGINGFACE_TOKEN required for Hugging Face Inference Providers",
                code="MISSING_CONFIG",
                category="system_error",
                recovery={
                    "action": "Set HF_TOKEN environment variable (get free token from https://huggingface.co/settings/tokens)",
                    "related_tools": ["health_check"],
                    "workflow": [
                        "1. Get free token: https://huggingface.co/settings/tokens",
                        "2. Set: export HF_TOKEN=your_token",
                        "3. Restart MCP server",
                        "4. Retry consult tool"
                    ]
                }
            )
        # Clean model name (remove hf: prefix if present)
        if model.startswith("hf:"):
            model = model[3:]
        # Default model if auto
        if model == "auto":
            model = "deepseek-ai/DeepSeek-R1:fastest"  # Default HF model
        # Qwen shorthand: bare "qwen" or "qwen2.5" → full HF model ID
        elif model.lower() in ("qwen", "qwen2.5"):
            model = "Qwen/Qwen2.5-72B-Instruct:fastest"
        # Use HF model with :fastest or :cheapest suffix for auto-selection (if not already present)
        elif ":" not in model:
            model = f"{model}:fastest"  # Auto-select fastest provider
        provider = "hf"  # may arrive as "auto" via model-prefix detection
        logger.info(f"Using Hugging Face Inference Providers: {model}")
    elif provider == "auto":
        # Auto-select: Try Ollama first (local, free), then HF.
        # Reuse the registry's cached probe instead of a second inline socket
        # connect — same source of truth, and it benefits from the TTL cache.
        local_off = _switched_off_outcome("ollama:local")
        ollama_available = local_off is None and _ollama_available()
        # The local route needs a model: the caller's, the configured one, or
        # the endpoint's only served one. With none, auto routing falls through
        # to the HF fallback.
        auto_local_model = (
            await asyncio.to_thread(resolve_local_model)
            if ollama_available and model == "auto" else ""
        )
        local_model_named = model != "auto" or bool(auto_local_model)

        if ollama_available and local_model_named:
            # Prefer Ollama (local, free, no token needed)
            base_url = model_base_url()
            local_endpoint = classify_endpoint(base_url)
            api_key = "ollama"
            model = auto_local_model if model == "auto" else model
            provider = "ollama"
            logger.info(f"Auto-selected Ollama (local): {model}")
        else:
            # Fallback: HF if a token is configured; otherwise give up.
            hf_token = os.getenv("HF_TOKEN") or os.getenv("HUGGINGFACE_TOKEN")
            hf_off = _switched_off_outcome("hf:router") if hf_token else None

            if hf_token and hf_off is None:
                base_url = "https://router.huggingface.co/v1"
                api_key = hf_token
                model = "deepseek-ai/DeepSeek-R1:fastest" if model == "auto" else model
                if ":" not in model and not model.startswith("deepseek-ai/") and not model.startswith("openai/gpt-oss"):
                    model = f"{model}:fastest"
                provider = "hf"
                logger.info(f"Auto-selected Hugging Face: {model}")
            elif ollama_available:
                # Reachable, but no model is named and no HF token to fall back on.
                return _model_not_configured_outcome()
            elif hf_off is not None or local_off is not None:
                # Say what stopped the route instead of "start Ollama or set
                # HF_TOKEN", which would not help.
                return hf_off or local_off
            elif not await asyncio.to_thread(_configured_endpoint_is_ollama):
                configured = display_url(model_base_url())
                return InferenceOutcome.failed(
                    f"No provider available. The model server at {configured} is not "
                    "reachable and HF_TOKEN is not configured.",
                    code="MISSING_CONFIG",
                    category="system_error",
                    recovery={
                        "action": (
                            f"Start the model server at {configured} or check "
                            "UNITARES_MODEL_BASE_URL, or set HF_TOKEN for the "
                            "Hugging Face fallback"
                        ),
                        "related_tools": ["health_check", "list_inference_hosts"],
                    },
                )
            else:
                return InferenceOutcome.failed(
                    "No provider available. Ollama not running and HF_TOKEN not configured.",
                    code="MISSING_CONFIG",
                    category="system_error",
                    recovery={
                        "action": "Start Ollama (recommended) or set HF_TOKEN",
                        "related_tools": ["health_check"],
                        "workflow": [
                            "1. Install & run Ollama: ollama serve (recommended - free, local)",
                            "2. Or get HF token: https://huggingface.co/settings/tokens",
                            "3. Retry consult tool"
                        ]
                    }
                )
    else:
        # Unknown provider value. Pydantic schema (Literal["auto","hf","ollama"])
        # blocks this in normal MCP calls; only direct calls can reach here.
        return InferenceOutcome.failed(
            f"Unknown provider '{provider}'. Expected one of: auto, hf, ollama.",
            code="INVALID_PROVIDER",
            category="validation_error",
        )
    
    # The local route has no built-in model: with none named, nothing is sent.
    if provider == "ollama" and not model:
        return _model_not_configured_outcome()

    # All HF routes (host id, provider, model prefix, and auto fallback) share
    # the same observed account readiness. Listing a host must not be the only
    # path that respects its cooldown.
    if provider == "hf":
        cooling = host_availability.cooldown("hf:router")
        if cooling is not None:
            return _hf_cooldown_failure(cooling)

    execution_started = False
    try:
        started = time.monotonic()

        logger.debug(f"Calling model '{model}' via {display_url(base_url)} for task_type='{task_type}'")

        # Use AsyncOpenAI rather than an executor-wrapped sync client. The
        # latter keeps running after task cancellation, so a cold or wedged
        # provider could outlive consult's public deadline. Async HTTP I/O is
        # cancelled with this task, and asyncio.timeout supplies an aggregate
        # wall-clock cap in addition to HTTPX's per-phase timeouts.
        client = OpenAI(
            base_url=base_url,
            api_key=api_key,
            timeout=request.timeout_s,
            max_retries=0,
            # Never follow a redirect, and never send a local endpoint's
            # prompt through an environment proxy (no_redirect_http_client).
            # The Hugging Face router and an external endpoint keep the
            # environment's proxy.
            http_client=no_redirect_http_client(
                local=local_endpoint is not None and local_endpoint.is_local
            ),
        )
        try:
            async with asyncio.timeout(request.timeout_s):
                execution_started = True
                pending_response = client.chat.completions.create(
                    model=model,
                    messages=[{"role": "user", "content": prompt}],
                    max_tokens=max_tokens,
                    temperature=temperature,
                )
                # Some downstream tests and embedders retain a synchronous
                # mock at the historical OpenAI patch seam. Production's
                # AsyncOpenAI result is always awaitable.
                response = (
                    await pending_response
                    if inspect.isawaitable(pending_response)
                    else pending_response
                )
        finally:
            close = getattr(client, "close", None)
            if close is not None:
                try:
                    close_result = close()
                    if inspect.isawaitable(close_result):
                        await close_result
                except Exception as close_error:
                    # Cleanup must never replace an active CancelledError (or a
                    # provider exception) and turn cancellation into a normal
                    # failed outcome. Async cancellation remains uncaught; an
                    # ordinary close failure is diagnostic only.
                    logger.warning(
                        "Could not close async inference client: %s",
                        close_error,
                    )
        latency_ms = int((time.monotonic() - started) * 1000)
        
        message = response.choices[0].message
        result_text = message.content or ""
        # Ollama's OpenAI-compat adapter surfaces a non-standard `reasoning`
        # field for thinking-style models (gemma4, deepseek-r1, etc.). When a
        # model exhausts max_tokens while reasoning and never emits a final
        # answer, `content` comes back empty but `reasoning` holds the trace.
        # Returning empty would hide the model's output entirely; surface the
        # reasoning instead so callers can see what the model was working on.
        reasoning_text = getattr(message, "reasoning", None) or ""
        if not result_text and reasoning_text:
            logger.warning(
                f"Model '{model}' returned empty content with "
                f"{len(reasoning_text)} chars of reasoning — likely hit "
                "max_tokens mid-thought. Returning reasoning trace."
            )
            result_text = (
                "[Model hit token limit before emitting a final answer; "
                "returning the thinking trace it produced.]\n\n"
                + reasoning_text
            )
        tokens_used = response.usage.total_tokens if hasattr(response, 'usage') else 0
        model_used = getattr(response, 'model', model)
        if provider == "hf":
            await _clear_hf_cooldown_bounded()
        
        # Estimate Energy cost (simple: +0.01 per call; refine later based on tokens)
        # Free/local models (llama, qwen, gemma): minimal cost.
        # Everything else gets the default estimate.
        if "llama" in model.lower() or "qwen" in model.lower() or "gemma" in model.lower():
            energy_cost = 0.01  # Free tier
        else:
            energy_cost = 0.03  # Default estimate
        
        # Wire-compatible estimate field (no synthetic governance update; #2484)
        logger.info(f"Model inference: model={model_used}, tokens={tokens_used}, energy_cost={energy_cost}")

        # Determine routing method by the resolved provider, not by substring
        # matching on the URL — UNITARES_MODEL_BASE_URL may point at a non-local
        # host and the route is still Ollama.
        if provider == "hf":
            routed_via = "huggingface"
        elif provider == "ollama":
            routed_via = "ollama"
        else:
            routed_via = "direct"

        host = await asyncio.to_thread(host_for_routed_provider, provider)
        finish_reason = getattr(response.choices[0], "finish_reason", None)
        if not isinstance(finish_reason, str):
            finish_reason = None
        inference = {
            "schema": "unitares.inference_result.v0",
            "host_id": host.get("host_id"),
            "provider_kind": host.get("provider_kind", provider),
            "transport": host.get("transport", "direct"),
            "model_used": model_used,
            "task_type": task_type,
            "privacy_class": host.get("privacy_class", privacy),
            "cost_class": host.get("cost_class", "unknown"),
            "accountability_class": host.get("accountability_class", "tool_evidence"),
            "requesting_agent_uuid": request.requesting_agent_uuid,
            "latency_ms": latency_ms,
            "tokens_used": tokens_used,
            "energy_cost": energy_cost,
            "prompt_hash": _sha256_text(prompt),
            "response_hash": _sha256_text(result_text),
            "finish_reason": finish_reason,
            "configured_by": (
                "operator" if host.get("provider_kind") == "hf" else "local_runtime"
            ),
            "warnings": [],
        }
        if (
            provider == "ollama"
            and local_endpoint is not None
            and not local_endpoint.is_local
        ):
            # The registry's ollama:local record describes the default, loopback
            # endpoint. A configured endpoint that classifies external received
            # this prompt, so the record must say so rather than claim local.
            inference["privacy_class"] = "external"
            inference["cost_class"] = "unknown"
            inference["warnings"].append(
                "local_route_endpoint_external: the configured model endpoint "
                f"({local_endpoint.host}) is not on a network the server treats "
                "as the operator's"
            )
        
        return InferenceOutcome(
            response=result_text,
            inference=inference,
            routed_via=routed_via,
            task_type=task_type,
            model_used=model_used,
            tokens_used=tokens_used,
            energy_cost=energy_cost,
            message=f"Model inference completed via {routed_via}",
        )
        
    except Exception as e:
        # Provide helpful error message. Provider text can quote the
        # endpoint, and the endpoint can carry credentials.
        error_msg = redact_url_credentials(str(e), base_url)
        provider_unavailable = None
        # Use the HTTP status, not arbitrary exception text: only a response
        # from the HF router establishes account unavailability. Model access
        # errors (403/404) and transient server errors do not disable the host.
        status_code = getattr(e, "status_code", None)
        if provider == "hf" and status_code in (401, 402, 429):
            provider_unavailable = await host_availability.record_unavailable_async(
                "hf:router",
                {"reason": "auth" if status_code == 401 else "quota", "stated_reset": None},
                detail=f"HF router returned HTTP {status_code}",
            )
        if provider_unavailable is not None:
            error_code = "RATE_LIMIT_EXCEEDED" if status_code == 429 else "INFERENCE_HOST_UNAVAILABLE"
            recovery_hint = (
                "Check the Hugging Face account's authentication or credits; "
                f"use local inference or retry after {provider_unavailable['retry_after']}."
            )
        elif isinstance(e, TimeoutError):
            error_msg = (
                f"request exceeded the {request.timeout_s:g}s wall-clock timeout"
            )
            error_code = "TIMEOUT"
            recovery_hint = "Try a shorter prompt or increase timeout"
        elif "timeout" in error_msg.lower():
            error_code = "TIMEOUT"
            recovery_hint = "Try a shorter prompt or increase timeout"
        elif "rate limit" in error_msg.lower():
            error_code = "RATE_LIMIT_EXCEEDED"
            recovery_hint = "Wait a moment and retry, or use a different model"
        elif (
            provider == "ollama"
            and any(marker in error_msg.lower() for marker in ("connection refused", "connection error", "failed to establish", "connect"))
        ):
            error_code = "MODEL_PROVIDER_UNAVAILABLE"
            if await asyncio.to_thread(_configured_endpoint_is_ollama):
                recovery_hint = (
                    "Ollama is not reachable. Start Ollama, or explicitly opt into fallback "
                    "routing with privacy='auto' or privacy='cloud' and provider='hf'."
                )
            else:
                recovery_hint = (
                    f"The model server at {display_url(base_url)} is not reachable. Start it, or check "
                    "UNITARES_MODEL_BASE_URL; or opt into fallback routing with "
                    "privacy='auto' or privacy='cloud' and provider='hf'."
                )
        elif "not found" in error_msg.lower() or "invalid" in error_msg.lower():
            error_code = "MODEL_NOT_AVAILABLE"
            if provider == "ollama" and await asyncio.to_thread(_configured_endpoint_is_ollama):
                recovery_hint = (
                    f"Model '{model}' is not pulled on this host. "
                    f"Run `ollama list` to see available models, `ollama pull {model}` to fetch it, "
                    "or call with privacy='auto' to allow configured cloud fallback."
                )
            elif provider == "ollama":
                recovery_hint = (
                    f"Model '{model}' is not served by {display_url(base_url)}. List what it serves "
                    "(GET {base}/models, or `unitares model`), then set UNITARES_MODEL_ID; "
                    "or call with privacy='auto' to allow configured cloud fallback."
                ).replace("{base}", display_url(base_url))
            else:
                recovery_hint = (
                    f"Model '{model}' not available on this provider. "
                    "Check the provider's model catalog or try a different model."
                )
        else:
            error_code = "INFERENCE_ERROR"
            recovery_hint = "Check provider configuration and model availability"

        # A classified failure (provider unreachable, model not pulled, timeout,
        # rate limit) is an expected operating condition, reported to the caller
        # with its code and recovery hint: one warning line, no traceback. On an
        # install with no model configured every consult lands here, and a
        # chained traceback per call buried the server log. Only an unclassified
        # failure keeps the traceback, where it is the evidence.
        if error_code == "INFERENCE_ERROR":
            logger.error(f"Model inference failed: {e}", exc_info=True)
        else:
            logger.warning(f"Model inference failed ({error_code}): {e}")
        
        # Registry route facts for the attempt, so a failed call still says
        # whether it was tried locally or off-box. Only for a resolved
        # provider: an unresolved one names no route.
        route_details: dict[str, Any] = {}
        if provider in ("ollama", "hf"):
            routed_host = await asyncio.to_thread(host_for_routed_provider, provider)
            route_details = {
                "host_id": routed_host.get("host_id"),
                "provider_kind": routed_host.get("provider_kind"),
                "privacy_class": routed_host.get("privacy_class"),
            }
        return InferenceOutcome.failed(
            f"Model inference failed: {error_msg}",
            code=error_code,
            category="system_error",
            details={
                "model_requested": model,
                "base_url": display_url(base_url) if base_url else base_url,
                "task_type": task_type,
                **route_details,
                **({"provider_unavailable": provider_unavailable} if provider_unavailable else {}),
            },
            recovery={
                "action": recovery_hint,
                "related_tools": ["health_check", "admin"],
                "workflow": [
                    "1. Check provider configuration",
                    "2. Verify model is available (`ollama list` for local)",
                    "3. For local failures, start Ollama or pull the requested model",
                    "4. To allow fallback, retry with privacy='auto' or privacy='cloud' and provider='hf'",
                    "5. Check server logs for details"
                ]
            },
            execution_started=execution_started,
        )


# Deprecated 2026-10-16 in favour of consult(effort='standard'), which reaches
# the same local host through run_model_inference. The internal callers moved in
# #2849 and #2851. The public name was pruned after its deprecation window
# (no earlier than 2026-12-02); the handler stays importable for internal
# callers that still drive run_model_inference through it.
@mcp_tool(
    "call_model",
    timeout=_call_model_timeout(),
    deprecated=True,
    superseded_by="consult",
    register=False,
)
async def handle_call_model(arguments: Dict[str, Any]) -> Sequence[TextContent]:
    """Call a standard advisory model for reasoning, generation, or analysis."""
    prompt, error = require_argument(arguments, "prompt")
    if error:
        return [error]

    requesting_agent_uuid = (
        get_context_resolved_agent_id() or arguments.get("agent_id")
    )
    request = CallModelRequest(
        prompt=str(prompt),
        requesting_agent_uuid=requesting_agent_uuid,
        model=str(arguments.get("model", "auto")),
        provider=str(arguments.get("provider", "auto")),
        host_id=(str(arguments["host_id"]) if arguments.get("host_id") else None),
        task_type=str(arguments.get("task_type", "reasoning")),
        max_tokens=int(arguments.get("max_tokens", 2048)),
        temperature=float(arguments.get("temperature", 0.7)),
        privacy=(str(arguments["privacy"]) if arguments.get("privacy") else None),
        timeout_s=_provider_timeout_s(),
    )
    outcome = await run_model_inference(request)
    record_inference_call("call_model", requesting_agent_uuid, outcome)
    if not outcome.ok:
        failure = outcome.failure
        assert failure is not None
        return [error_response(
            failure.message,
            error_code=failure.code,
            error_category=failure.category,
            details=failure.details,
            recovery=failure.recovery,
        )]

    return success_response({
        "success": True,
        "response": outcome.response,
        "model_used": outcome.model_used,
        "tokens_used": outcome.tokens_used,
        "energy_cost": outcome.energy_cost,
        "routed_via": outcome.routed_via,
        "task_type": outcome.task_type,
        "inference": outcome.inference,
        "message": outcome.message,
    }, agent_id=requesting_agent_uuid, arguments=arguments)
