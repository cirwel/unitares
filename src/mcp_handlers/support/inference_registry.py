"""Inference host registry for model delegation.

Exposes what the server can route today: the synchronous local hosts (Ollama, HF
via ``call_model``) plus the strong-heterogeneous subscription-CLI hosts (Codex,
Claude, Antigravity, Hermes, Muse, Grok, OpenCode) served ASYNCHRONOUSLY via the
agent-orchestrator (``host_adapter.py``).
It does not store credentials; availability is probed live (socket / resolved CLI /
opt-in flag). The strong hosts are an operator extension (the agent
orchestrator, not started by the default install), gated by
``UNITARES_HOST_ADAPTER_ENABLED`` and the orchestrator bearer.

**Availability is not callability.** ``available`` answers "could this adapter
run if something invoked it". ``accepts_host_id_from`` answers the question an
agent actually has: "which tools will accept this host as a ``host_id``
argument". They diverge in the ordinary case: every subscription-CLI adapter
is reachable from ``delegate_inference`` and ``consult`` on every install, while ``available``
goes false on any install where the opt-in flag is off, the CLI is absent, or
the orchestrator bearer is unset. Reachability is a routing contract and must
not flap with runtime readiness. A host that advertises itself as usable while
nothing can call it is a discoverability lie, so a genuinely unwired record
carries ``accepts_host_id_from=[]``. Wire a caller -> update reachability and
implementation status in the same change.

``accepts_host_id_from`` is deliberately a claim about *parameter validity*, not
about traffic. This registry does not see all inference: ``llm_delegation.py``
opens the Ollama endpoint directly for the dialectic, knowledge-synthesis, and
check-in-coaching paths, none of which take a ``host_id`` or consult this
module. So ``ollama:local`` carries ``["call_model", "consult"]`` — the tools that will
accept it as an argument — and that is not a claim that ``call_model`` is the
only code reaching Ollama. Do not "fix" it to enumerate those callers; that
would answer a question no caller of this registry is asking.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, replace
import hashlib
import os
import socket
import threading
import time
from typing import Any
from urllib.parse import urlparse

from src import inference_config
from src.local_inference_env import (
    classify_endpoint,
    default_local_model,
    model_base_url,
    ollama_base_url,
    served_models,
)

from . import host_availability
from .host_adapter import (
    HOST_ADAPTER_EXTENSION,
    host_adapter_available,
    host_adapter_ids,
    host_adapter_lane_configured,
    host_adapter_note,
)


# ---------------------------------------------------------------------------
# Shared local-inference primitives. Every code path that reaches the local
# Ollama endpoint — call_model, delegate_inference evidence hashing, and the
# internal llm_delegation lane (dialectic synthetic reviewer, knowledge
# synthesis, check-in coaching) — resolves the base URL, default model, and
# availability through these, so UNITARES_MODEL_BASE_URL / UNITARES_MODEL_ID
# cannot split the plane between two hosts or two defaults. The base URL and
# default model are resolved in src/local_inference_env.py (re-exported here),
# which the agent processes share, so the orchestrated reviewer and the local
# residents read the same host as the server.
# ---------------------------------------------------------------------------


def sha256_text(text: str) -> str:
    """Provenance hash used for prompt/response evidence fields."""
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


_SCHEME_DEFAULT_PORTS = {"https": 443, "http": 80}


def _ollama_host_port() -> tuple[str, int]:
    """Host and port the configured local endpoint's requests go to.

    A URL with no port uses its scheme's default, the port the OpenAI client
    will actually connect to (443 for https). 11434 is only the fallback for
    a URL whose scheme names no default.
    """
    parsed = urlparse(ollama_base_url())
    port = parsed.port or _SCHEME_DEFAULT_PORTS.get((parsed.scheme or "").lower(), 11434)
    return parsed.hostname or "localhost", port


@dataclass(frozen=True)
class InferenceHost:
    host_id: str
    display_name: str
    provider_kind: str
    transport: str
    configured: bool
    available: bool
    privacy_class: str
    cost_class: str
    accountability_class: str
    capabilities: list[str]
    models: list[str]
    implementation_status: str
    notes: str
    # Agent-callable tools that actually route to this host. Empty = registered
    # but unreachable; see the module docstring.
    accepts_host_id_from: list[str]
    # Set while the provider is cooling down after a quota or auth failure
    # (host_availability): why, and when the next call re-checks it.
    cooldown: dict[str, Any] | None = None
    # The optional service this host needs beyond the default install, or None
    # for hosts the default install can reach (see inference_extensions()).
    extension: str | None = None
    # The model family this host serves, from the shared vocabulary in
    # src/inference_config.py (an operator file may set it). Descriptive here:
    # consult reads the family from the loaded config, not from this field.
    family: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


_OLLAMA_PROBE_TTL_S = 5.0
# {"ts": monotonic seconds of last probe, "available": last result, "primed": bool}
_ollama_probe_cache: dict[str, Any] = {"ts": 0.0, "available": False, "primed": False}


_OLLAMA_PROBE_BUDGET_S = 0.5


_resolve_lock = threading.Lock()
# (host, port) -> [thread, result list, finished-at or None]. At most one
# resolver thread exists per endpoint: a probe that finds one running joins it
# instead of starting another, so a resolver that never answers costs one
# thread. A lookup that finished after its caller gave up is kept for
# _RESOLVE_REUSE_S, so a resolver that is merely slower than the probe budget
# still lets the next probe connect instead of timing out forever.
_resolve_inflight: dict[tuple[str, int], list] = {}
_RESOLVE_REUSE_S = 30.0


def _resolve_within(host: str, port: int, budget_s: float) -> list:
    """``getaddrinfo`` bounded by ``budget_s``; an empty list when it is not
    answered in time. getaddrinfo has no timeout of its own, and callers run
    this probe on the event loop during auto routing, so a stalled resolver
    must not hold them past the probe budget.
    """
    key = (host, port)
    now = time.monotonic()
    with _resolve_lock:
        entry = _resolve_inflight.get(key)
        if entry is not None and not entry[0].is_alive():
            finished_at = entry[2]
            if entry[1] and finished_at is not None and now - finished_at < _RESOLVE_REUSE_S:
                return list(entry[1])
            entry = None  # an old or empty answer: resolve again
        if entry is None:
            entry = [None, [], None]

            def run(slot=entry) -> None:
                try:
                    slot[1].extend(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
                except Exception:
                    pass
                slot[2] = time.monotonic()

            worker = threading.Thread(target=run, name="model-endpoint-resolve", daemon=True)
            entry[0] = worker
            _resolve_inflight[key] = entry
            worker.start()
    worker, result = entry[0], entry[1]
    worker.join(budget_s)
    if worker.is_alive():
        return []
    return list(result)


def _probe_ollama_socket() -> bool:
    """True when a TCP connection to the configured endpoint succeeds.

    Family-neutral: an IPv6 endpoint (``http://[::1]:11434/v1``, an RFC 4193
    address) is probed over IPv6, and a name that resolves to both families
    is tried on each address in turn. This is an availability probe only;
    whether the endpoint is local is decided from its URL, never from DNS.
    """
    host, port = _ollama_host_port()
    # One budget for the whole probe, not per address: a name with several
    # A/AAAA records must not stretch it to 0.5 s x the record count.
    deadline = time.monotonic() + _OLLAMA_PROBE_BUDGET_S
    addresses = _resolve_within(host, port, _OLLAMA_PROBE_BUDGET_S)
    if not addresses:
        return False
    for index, (family, socktype, proto, _canon, sockaddr) in enumerate(addresses):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        # Each address gets an equal share of what is left, so a blackholed
        # first address (an unroutable AAAA, say) cannot starve a working one.
        remaining /= len(addresses) - index
        try:
            sock = socket.socket(family, socktype, proto)
        except Exception:
            continue
        try:
            sock.settimeout(remaining)
            if sock.connect_ex(sockaddr) == 0:
                return True
        except Exception:
            pass
        finally:
            sock.close()
    return False


def _ollama_available() -> bool:
    """Reachability of the local Ollama endpoint, cached for a short TTL.

    The probe is a BLOCKING socket connect (up to 500ms when Ollama is down). It
    is reached from every host-registry read — including the unauthenticated
    ``pre_onboard`` tools ``list_inference_hosts`` / ``describe_inference_host``.
    Caching bounds how often we re-probe so the blocking call cannot be amplified
    into event-loop pressure by repeated calls, and so a single host lookup or a
    success-path routing check does not re-run the socket connect. Async callers
    should still offload the first (cache-priming) probe off the loop — see the
    ``asyncio.to_thread`` use in the handlers.
    """
    now = time.monotonic()
    cache = _ollama_probe_cache
    if cache["primed"] and (now - cache["ts"]) < _OLLAMA_PROBE_TTL_S:
        return bool(cache["available"])
    available = _probe_ollama_socket()
    cache["ts"] = now
    cache["available"] = available
    cache["primed"] = True
    return available


def _hf_token_present() -> bool:
    return bool(os.getenv("HF_TOKEN") or os.getenv("HUGGINGFACE_TOKEN"))


def _local_models(configured: str) -> list[str]:
    """What an agent may pick on the local route: the models the endpoint
    lists when it answers (only while it is reachable, so a down endpoint costs
    no request), else the configured default alone."""
    listed = served_models() if _ollama_available() else None
    if listed:
        return list(listed)
    return [configured] if configured else []


def _host_needed(
    host_id: str,
    provider_kind: str,
    *,
    only: str | None,
    kind: str | None,
) -> bool:
    """Whether this registry read needs the named host's live probes."""
    if only is not None and host_id != only:
        return False
    if kind and provider_kind != kind:
        return False
    return True


def _static_hosts(
    *,
    only: str | None = None,
    provider_kind: str | None = None,
) -> list[InferenceHost]:
    ollama_model = default_local_model()
    # A switched-off endpoint is not contacted, not even to learn it is up.
    local_on = inference_config.host_switched_off("ollama:local") is None
    need_ollama = _host_needed(
        "ollama:local", "ollama", only=only, kind=provider_kind
    )
    local_models = _local_models(ollama_model) if local_on and need_ollama else []
    hf_configured = _hf_token_present()
    hf_cooldown = host_availability.cooldown("hf:router")
    # The record describes the configured endpoint, not the loopback default:
    # an endpoint that classifies external is neither local nor free.
    local_route_is_local = classify_endpoint(model_base_url()).is_local
    hosts = [
        InferenceHost(
            host_id="ollama:local",
            display_name="Ollama local",
            provider_kind="ollama",
            transport="openai_compatible_http",
            # Configured and available describe the endpoint. With no model
            # named, a call must pass one explicitly; models is then empty and
            # the notes say so.
            configured=True,
            available=local_on and need_ollama and _ollama_available(),
            privacy_class="local" if local_route_is_local else "external",
            cost_class="local_free" if local_route_is_local else "unknown",
            accountability_class="tool_evidence",
            capabilities=["reasoning", "generation", "analysis"],
            models=local_models,
            implementation_status="active",
            # host_id="ollama:local" forces privacy='local', so an endpoint
            # that classifies external cannot be selected by host id; the
            # record says so instead of advertising a call that is refused.
            accepts_host_id_from=["call_model", "consult"] if local_route_is_local else [],
            # Each problem the record has is named: an operator who fixes
            # one must not find the host still unusable without a reason.
            notes=(
                (
                    "Pass consult(model=...) with one of models to choose. "
                    + (
                        f"Without one, {ollama_model} (UNITARES_MODEL_ID) is used."
                        if ollama_model
                        else "No default is configured (UNITARES_MODEL_ID); without "
                        "a model, a call uses the sole served model only when "
                        "UNITARES_MODEL_BASE_URL is explicitly configured, "
                        "or is refused with MODEL_NOT_CONFIGURED."
                    )
                )
                if local_route_is_local
                else "The configured model endpoint classifies external, so "
                "host_id='ollama:local' (which requests local privacy) is refused. "
                "Reach it with consult(privacy='cloud_allowed') or the deprecated "
                "call_model(provider='ollama', privacy='auto' or 'cloud'), or reclassify it "
                "with UNITARES_MODEL_LOCAL_HOSTS or UNITARES_TRUSTED_NETWORKS."
                + (
                    ""
                    if ollama_model
                    else " No model is named: set UNITARES_MODEL_ID to a model the "
                    "endpoint serves (`unitares model` lists them)."
                )
            ),
        ),
        InferenceHost(
            host_id="hf:router",
            display_name="Hugging Face Inference Providers",
            provider_kind="hf",
            transport="openai_compatible_http",
            configured=hf_configured,
            available=hf_configured and hf_cooldown is None,
            privacy_class="external_cloud",
            cost_class="token_or_free_tier",
            accountability_class="tool_evidence",
            capabilities=["reasoning", "generation", "analysis"],
            models=["deepseek-ai/DeepSeek-R1:fastest", "Qwen/Qwen2.5-72B-Instruct:fastest"],
            implementation_status="active",
            accepts_host_id_from=["call_model", "consult"],
            cooldown=hf_cooldown,
            notes=(
                "Requires HF_TOKEN or HUGGINGFACE_TOKEN in the server environment. "
                "Availability means configured with no known quota/auth cooldown; "
                "credits and authentication are not proactively checked."
            ),
        ),
        InferenceHost(
            host_id="codex:host-adapter",
            display_name="Codex host adapter",
            provider_kind="codex_host_adapter",
            transport="host_adapter",
            configured=host_adapter_lane_configured(),
            extension=HOST_ADAPTER_EXTENSION,
            available=(
                host_adapter_available("codex:host-adapter")
                if _host_needed(
                    "codex:host-adapter",
                    "codex_host_adapter",
                    only=only,
                    kind=provider_kind,
                )
                else False
            ),
            cooldown=host_availability.cooldown("codex:host-adapter"),
            privacy_class="operator_authorized_external",
            cost_class="subscription_backed",
            accountability_class="tool_evidence",
            capabilities=["reasoning", "review", "summarize"],
            models=["codex"],
            implementation_status="active",
            accepts_host_id_from=["delegate_inference", "consult"],
            notes=(
                "Agent-callable through consult or delegate_inference. Subscription-backed "
                "Codex served ASYNC via the agent-orchestrator (or, under the `unitares` "
                "command, by this server itself), not the sync "
                "call_model path. Requires "
                "UNITARES_HOST_ADAPTER_ENABLED=1, a codex CLI (PATH, "
                "~/.local/bin/codex, or UNITARES_CODEX_CLI) authenticated "
                "against the operator's ChatGPT subscription, and "
                "AGENT_ORCHESTRATOR_BEARER_TOKEN where the orchestrator runs it. The model-aware app-server "
                "transport reports the selected/effective model, provider, "
                "service tier, per-turn usage, and explicit reroutes. Set "
                "UNITARES_CODEX_APP_SERVER_INSTRUMENTATION=0 to use the older "
                "exec JSONL path, which intentionally reports the model as "
                "unavailable. Separately, the dialectic reviewer "
                "runs its own Codex lane via UNITARES_DIALECTIC_REVIEWER_HOST "
                "(agents/dialectic_reviewer/), which does not route through "
                "this registry."
            ),
        ),
        InferenceHost(
            host_id="claude:host-adapter",
            display_name="Claude host adapter",
            provider_kind="claude_host_adapter",
            transport="host_adapter",
            configured=host_adapter_lane_configured(),
            extension=HOST_ADAPTER_EXTENSION,
            available=(
                host_adapter_available("claude:host-adapter")
                if _host_needed(
                    "claude:host-adapter",
                    "claude_host_adapter",
                    only=only,
                    kind=provider_kind,
                )
                else False
            ),
            cooldown=host_availability.cooldown("claude:host-adapter"),
            privacy_class="operator_authorized_external",
            cost_class="subscription_backed",
            accountability_class="tool_evidence",
            capabilities=["reasoning", "review", "summarize"],
            models=["claude"],
            implementation_status="active",
            accepts_host_id_from=["delegate_inference", "consult"],
            notes=(
                "Agent-callable through consult or delegate_inference. Subscription-backed "
                "Claude (`claude -p`) runs with safe mode, no tools, and no "
                "session persistence via the agent-orchestrator (or, under the "
                "`unitares` command, by this server itself); it is not on "
                "the synchronous call_model path. Requires "
                "UNITARES_HOST_ADAPTER_ENABLED=1, an authenticated Claude CLI "
                "(PATH, ~/.local/bin/claude, or UNITARES_CLAUDE_CLI), and "
                "AGENT_ORCHESTRATOR_BEARER_TOKEN where the orchestrator runs it. Exact provider-reported model "
                "IDs, usage, cost, hashes, and latency are returned as evidence."
            ),
        ),
        InferenceHost(
            host_id="antigravity:host-adapter",
            display_name="Antigravity host adapter",
            provider_kind="antigravity_host_adapter",
            transport="host_adapter",
            configured=host_adapter_lane_configured(),
            extension=HOST_ADAPTER_EXTENSION,
            available=(
                host_adapter_available("antigravity:host-adapter")
                if _host_needed(
                    "antigravity:host-adapter",
                    "antigravity_host_adapter",
                    only=only,
                    kind=provider_kind,
                )
                else False
            ),
            cooldown=host_availability.cooldown("antigravity:host-adapter"),
            privacy_class="operator_authorized_external",
            cost_class="subscription_backed",
            accountability_class="tool_evidence",
            capabilities=["reasoning", "review", "summarize"],
            models=["antigravity"],
            implementation_status="active",
            accepts_host_id_from=["delegate_inference", "consult"],
            notes=(
                "Agent-callable through consult or delegate_inference. Subscription-backed "
                "Antigravity (`agy -p`, Google) runs in plan mode and its "
                "sandbox, from an empty temporary workspace with an "
                "allowlisted environment, via the agent-orchestrator (or, under the "
                "`unitares` command, by this server itself). A turn "
                "that stalls on a denied command is resumed up to twice, and "
                "one cut off at the output limit once. Requires "
                "UNITARES_HOST_ADAPTER_ENABLED=1, an authenticated agy CLI "
                "(PATH, ~/.local/bin/agy, or UNITARES_ANTIGRAVITY_CLI), and "
                "AGENT_ORCHESTRATOR_BEARER_TOKEN where the orchestrator runs it. The CLI reports usage but no "
                "exact model identifier."
            ),
        ),
        InferenceHost(
            host_id="hermes:host-adapter",
            display_name="Hermes host adapter",
            provider_kind="hermes_host_adapter",
            transport="host_adapter",
            configured=host_adapter_lane_configured(),
            extension=HOST_ADAPTER_EXTENSION,
            available=(
                host_adapter_available("hermes:host-adapter")
                if _host_needed(
                    "hermes:host-adapter",
                    "hermes_host_adapter",
                    only=only,
                    kind=provider_kind,
                )
                else False
            ),
            cooldown=host_availability.cooldown("hermes:host-adapter"),
            privacy_class="operator_authorized_external",
            cost_class="subscription_backed",
            accountability_class="tool_evidence",
            capabilities=["reasoning", "review", "summarize"],
            models=["hermes"],
            implementation_status="active",
            accepts_host_id_from=["delegate_inference", "consult"],
            notes=(
                "Agent-callable through consult or delegate_inference. Read-only "
                "Hermes Agent (`hermes chat --oneshot --format stream-json --safe-mode "
                "--max-turns 1 --toolsets \"\" --source tool`, default Nous Portal "
                "`z-ai/glm-5.3`, zhipu family) runs in an empty temporary workspace "
                "with an allowlisted environment via the agent-orchestrator (or, under "
                "the `unitares` command, by this server itself). Requires "
                "UNITARES_HOST_ADAPTER_ENABLED=1, an authenticated hermes CLI "
                "(~/.hermes/hermes-agent/.hermes/bin/hermes, PATH, ~/.local/bin/hermes, "
                "or UNITARES_HERMES_CLI), and AGENT_ORCHESTRATOR_BEARER_TOKEN where "
                "the orchestrator runs it. Exact provider-reported model IDs, token "
                "usage, and latency are returned as evidence."
            ),
        ),
        InferenceHost(
            host_id="muse:host-adapter",
            display_name="Muse host adapter",
            provider_kind="muse_host_adapter",
            transport="host_adapter",
            configured=host_adapter_lane_configured(),
            extension=HOST_ADAPTER_EXTENSION,
            available=(
                host_adapter_available("muse:host-adapter")
                if _host_needed(
                    "muse:host-adapter",
                    "muse_host_adapter",
                    only=only,
                    kind=provider_kind,
                )
                else False
            ),
            cooldown=host_availability.cooldown("muse:host-adapter"),
            privacy_class="operator_authorized_external",
            cost_class="subscription_backed",
            accountability_class="tool_evidence",
            capabilities=["reasoning", "review", "summarize"],
            models=["muse"],
            implementation_status="active",
            accepts_host_id_from=["delegate_inference", "consult"],
            notes=(
                "Agent-callable through consult or delegate_inference. Read-only "
                "Muse Code (`muse exec --json --preset empty`, default "
                "`muse-wonder-1.0`, meta family) runs in an empty temporary "
                "workspace with shell, writes, web tools and MCP disabled, via "
                "the agent-orchestrator (or, under the `unitares` command, by "
                "this server itself). Requires UNITARES_HOST_ADAPTER_ENABLED=1, "
                "an authenticated muse CLI (PATH, ~/.local/bin/muse, or "
                "UNITARES_MUSE_CLI), and AGENT_ORCHESTRATOR_BEARER_TOKEN where "
                "the orchestrator runs it. Provider-reported model IDs and token "
                "usage are returned as evidence when Muse emits them."
            ),
        ),
        InferenceHost(
            host_id="grok:host-adapter",
            display_name="Grok host adapter",
            provider_kind="grok_host_adapter",
            transport="host_adapter",
            configured=host_adapter_lane_configured(),
            extension=HOST_ADAPTER_EXTENSION,
            available=(
                host_adapter_available("grok:host-adapter")
                if _host_needed(
                    "grok:host-adapter",
                    "grok_host_adapter",
                    only=only,
                    kind=provider_kind,
                )
                else False
            ),
            cooldown=host_availability.cooldown("grok:host-adapter"),
            privacy_class="operator_authorized_external",
            cost_class="subscription_backed",
            accountability_class="tool_evidence",
            capabilities=["reasoning", "review", "summarize"],
            models=["grok"],
            implementation_status="active",
            accepts_host_id_from=["delegate_inference", "consult"],
            notes=(
                "Agent-callable through consult (or legacy delegate_inference). Read-only "
                "Grok Build (standalone `grok` CLI in isolated HOME with deny-all tool "
                "rules, or optional `cursor_sdk` fallback; default `grok-4.7`, xai "
                "family) runs with no tools in an empty temporary workspace via "
                "the agent-orchestrator (or, under the `unitares` command, by "
                "this server itself). Requires UNITARES_HOST_ADAPTER_ENABLED=1, "
                "an authenticated `grok` CLI (PATH, ~/.local/bin/grok, ~/.grok/bin/grok, "
                "or UNITARES_GROK_CLI) or a `cursor_sdk` Python interpreter, "
                "and AGENT_ORCHESTRATOR_BEARER_TOKEN where the orchestrator runs it."
            ),
        ),
        InferenceHost(
            host_id="opencode:host-adapter",
            display_name="OpenCode host adapter",
            provider_kind="opencode_host_adapter",
            transport="host_adapter",
            configured=host_adapter_lane_configured(),
            extension=HOST_ADAPTER_EXTENSION,
            available=(
                host_adapter_available("opencode:host-adapter")
                if _host_needed(
                    "opencode:host-adapter",
                    "opencode_host_adapter",
                    only=only,
                    kind=provider_kind,
                )
                else False
            ),
            cooldown=host_availability.cooldown("opencode:host-adapter"),
            privacy_class="operator_authorized_external",
            cost_class="token_or_free_tier",
            accountability_class="tool_evidence",
            capabilities=["reasoning", "review", "summarize"],
            models=["deepseek"],
            implementation_status="active",
            accepts_host_id_from=["delegate_inference", "consult"],
            notes=(
                "Agent-callable through consult or delegate_inference. Read-only "
                "OpenCode (`opencode --standalone run`, default "
                "`opencode/deepseek-v4.1-flash-free`, deepseek family; the "
                "operator model is fixed and a caller model must match it) runs in "
                "an empty temporary workspace with deny-all permissions, no MCP "
                "servers, and no project instructions, via the "
                "agent-orchestrator (or, under the `unitares` command, by this "
                "server itself). Requires UNITARES_HOST_ADAPTER_ENABLED=1, an "
                "authenticated opencode CLI (PATH, ~/.local/bin/opencode, or "
                "UNITARES_OPENCODE_CLI), and AGENT_ORCHESTRATOR_BEARER_TOKEN "
                "where the orchestrator runs it. Exact provider-reported model "
                "IDs are returned as evidence when session export emits them."
            ),
        ),
    ]
    if only is not None:
        hosts = [host for host in hosts if host.host_id == only]
    if provider_kind:
        hosts = [host for host in hosts if host.provider_kind == provider_kind]
    return hosts


def _base_hosts(
    *,
    only: str | None = None,
    provider_kind: str | None = None,
) -> list[InferenceHost]:
    """The registry's hosts, each with its family from the shared vocabulary.

    The two HTTP hosts read as unavailable while the operator's hosts file
    stops them; the CLI hosts' callers check the file themselves.
    ``only`` / ``provider_kind`` skip live probes for hosts the caller will
    discard, so a local Ollama read does not import-probe the Grok SDK.
    """
    hosts = []
    for host in _static_hosts(only=only, provider_kind=provider_kind):
        host = replace(host, family=inference_config.host_family(host.host_id))
        if host.provider_kind in ("ollama", "hf"):
            off = inference_config.host_switched_off(host.host_id)
            if off is not None:
                host = replace(host, available=False, notes=f"Not callable: {off}. {host.notes}")
        hosts.append(host)
    return hosts


def inference_extensions() -> dict[str, Any]:
    """Optional services some hosts need, and whether this server has them.

    Listed beside the hosts so an agent on a default install reads in one
    field why the subscription-CLI adapters are unavailable, instead of
    inferring it from three records that all say ``available: false``.
    """
    return {
        HOST_ADAPTER_EXTENSION: {
            "configured": host_adapter_lane_configured(),
            "host_ids": list(host_adapter_ids()),
            "serves": ["delegate_inference", "consult(effort='thorough')"],
            "note": host_adapter_note(),
        },
    }


def list_inference_hosts(
    *,
    include_unconfigured: bool = False,
    provider_kind: str | None = None,
) -> list[dict[str, Any]]:
    if isinstance(provider_kind, str):
        provider_kind = provider_kind.strip() or None
    hosts = _base_hosts(provider_kind=provider_kind)
    if not include_unconfigured:
        hosts = [host for host in hosts if host.configured]
    return [host.to_dict() for host in hosts]


def get_inference_host(host_id: str) -> dict[str, Any] | None:
    for host in _base_hosts(only=host_id):
        if host.host_id == host_id:
            return host.to_dict()
    return None


def host_for_routed_provider(provider: str) -> dict[str, Any]:
    host_id = "hf:router" if provider == "hf" else "ollama:local"
    host = get_inference_host(host_id)
    if host is not None:
        return host

    # Defensive fallback for future providers not yet in the static registry.
    return replace(
        _base_hosts(only="ollama:local")[0],
        host_id=f"{provider}:direct",
        display_name=f"{provider} direct",
        provider_kind=provider,
        transport="direct",
        configured=True,
        available=True,
        privacy_class="unknown",
        cost_class="unknown",
        implementation_status="unregistered",
        # This branch only runs on a provider call_model already routed, so it is
        # reachable by construction even though the catalog does not list it.
        accepts_host_id_from=["call_model"],
        notes="Provider was routed but is not registered in the inference host catalog.",
    ).to_dict()
