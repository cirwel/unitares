"""Every mechanism that can pause, hold, refuse or delay an agent.

This tuple is the single source for ``docs/STOP_PATHS.md``, which
``scripts/dev/stop_paths_catalog.py`` renders and checks in CI. The table
exists because hand-written prose about pausing kept drifting from the code:
the 2026-11-28 audit found every pause-claim conflict in prose, none in a
generated surface. Change behavior in code first, then the row here, then
re-run the generator.

Each record names the code that implements it as ``module:attribute``
(dotted attributes allowed). ``tests/test_stop_paths.py`` imports every one,
so a rename or removal fails CI until this table is updated.

This module is data only. Nothing imports it at runtime, and it changes no
behavior, threshold or posture.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class StopPath:
    name: str
    trigger: str
    stops: str
    under_observe: str
    under_enforce: str
    way_out: str
    symbols: tuple[str, ...]


# ``UNITARES_POLICY_ACTUATION`` selects the posture; ``observe`` is the default.
STOP_PATHS: tuple[StopPath, ...] = (
    StopPath(
        name="Policy circuit breaker",
        trigger=(
            "A check-in's policy evaluation (EISV, risk, CIRS) recommends "
            "`pause`, or the legacy `reject` label."
        ),
        stops="Nothing directly. Under enforce it creates a durable pause; see the Durable pause (write gate) row.",
        under_observe=(
            "The recommendation is kept in `policy_evaluation`; `decision` is "
            "rewritten to `proceed` / `guide` with `enforcement.applied=false`. "
            "No pause token is written and nothing is held."
        ),
        under_enforce=(
            "The check-in writes a durable pause token and sets the agent's "
            "status to `paused`. A `reject` is applied as a pause."
        ),
        way_out="The durable pause's exits.",
        symbols=(
            "src.agent_loop_detection:policy_actuation_posture",
            "src.agent_loop_detection:apply_policy_actuation_posture",
            "src.agent_loop_detection:execute_admitted_update_async",
            "src.agent_storage:pause_agent_with_token",
        ),
    ),
    StopPath(
        name="Invalid posture value",
        trigger=(
            "`UNITARES_POLICY_ACTUATION` is set to anything other than "
            "`observe` or `enforce`."
        ),
        stops=(
            "Every check-in, before any monitor, loop or prediction state "
            "changes."
        ),
        under_observe="Not applicable: no valid posture is in effect.",
        under_enforce="Not applicable: no valid posture is in effect.",
        way_out="The operator sets a valid value.",
        symbols=(
            "src.agent_loop_detection:policy_actuation_posture",
            "src.agent_loop_detection:validate_update_admission_async",
        ),
    ),
    StopPath(
        name="Durable pause (write gate)",
        trigger=(
            "The agent's status is `paused`: set by the circuit breaker under "
            "enforce, or still in place from earlier."
        ),
        stops=(
            "Check-ins (`sync_state`) and new shared-memory entries are "
            "refused, not queued. Dialectic moves are still accepted. Governed "
            "effects are vetoed."
        ),
        under_observe=(
            "An existing pause is enforced. No new pause is created by a "
            "reading."
        ),
        under_enforce="Enforced.",
        way_out=(
            "Expiry: once older than `PAUSE_AUTO_EXPIRE_SECONDS` (72 h "
            "default, `UNITARES_PAUSE_AUTO_EXPIRE_SECONDS`), the next gated "
            "call commits a durable resume. `self_recovery` quick (risk at "
            "most 0.40; an agent that has never checked in is not risk-checked, "
            "and a lost reading fails) or review (a reflection, plus risk under "
            "0.65; an agent that has never checked in passes the risk check, "
            "as does one whose latest persisted state proves the non-authored "
            "cold-start trap while `GOVERNANCE_NON_AUTHORED_COLD_START_GUARD` "
            "is on, the default; a lost reading fails), with no active void. "
            "A resolved dialectic review. `operator_resume_agent` "
            "with the operator token, refused while a void is active or risk is "
            "above 0.80 even with `force=True` (above 0.60, or when a measured "
            "risk reading was lost, it needs `force=True`; an agent that has "
            "never checked in needs no force). `agent(action='resume')` with "
            "the operator token, which reads neither risk nor void. Risk is "
            "frozen while paused, so above 0.80 only expiry, a dialectic "
            "review, that operator resume or, for the proven cold-start trap, "
            "`self_recovery` review lifts it."
        ),
        symbols=(
            "src.mcp_handlers.updates.phases:resolve_identity_and_guards",
            "src.mcp_handlers.support.agent_auth:check_agent_can_operate_async",
            "src.mcp_handlers.support.pause_ttl:describe_write_gate",
            "src.mcp_handlers.support.pause_ttl:maybe_auto_expire_pause_async",
            "config.governance_config:GovernanceConfig.PAUSE_AUTO_EXPIRE_SECONDS",
            "src.mcp_handlers.lifecycle.self_recovery:handle_self_recovery",
            "src.mcp_handlers.lifecycle.self_recovery:handle_quick_resume",
            "src.mcp_handlers.lifecycle.operations:handle_self_recovery_review",
            "src.mcp_handlers.lifecycle.recovery_policy:read_risk_authority",
            "src.cold_start_risk_confirmation:evaluate_non_authored_cold_start_trap",
            "config.governance_config:GovernanceConfig.NON_AUTHORED_COLD_START_GUARD_ENABLED",
            "src.mcp_handlers.dialectic.resolution:execute_resolution",
            "src.mcp_handlers.lifecycle.self_recovery:handle_operator_resume_agent",
            "src.mcp_handlers.lifecycle.self_recovery:OPERATOR_RESUME_HARD_RISK_LIMIT",
            "src.mcp_handlers.lifecycle.operations:handle_resume_agent",
        ),
    ),
    # Effect veto: since #3438 the `high-risk` verdict term vetoes only under
    # enforce (or an invalid posture value); under observe it is returned as
    # advice (`verdict_advisory`).
    StopPath(
        name="Effect veto",
        trigger=(
            "The lease plane calls `POST /v1/effect-veto` before committing a "
            "governed effect, such as an agent spawn. Governed effects are off "
            "by default."
        ),
        stops=(
            "That one effect. It is vetoed when the proposer's identity is "
            "archived, disabled, deleted or paused; its continuity token does "
            "not re-certify as strong; effect binding is enforced and the "
            "grant does not cover the effect; its latest stored check-in has "
            "an action other than `approve` / `guide`; or, except under "
            "observe, that check-in has verdict `high-risk`. A proposer with no "
            "stored state skips the verdict and action terms only. A failed "
            "governance read returns 503 so the caller fails closed."
        ),
        under_observe=(
            "A `high-risk` verdict does not veto: the effect is allowed and the "
            "response carries `verdict_advisory: true`. The stored action is "
            "the effective one (`guide` for an observed pause), so no EISV "
            "reading vetoes an effect. The identity, token, binding and action "
            "terms apply."
        ),
        under_enforce=(
            "Every term applies: a `high-risk` verdict vetoes, and so does a "
            "stored pause action. An invalid posture value keeps the "
            "`high-risk` veto."
        ),
        way_out=(
            "Clear the term that fired: present a strong continuity token, "
            "leave the pause, or, under enforce, check in again with a verdict "
            "other than `high-risk`."
        ),
        symbols=(
            "src.http_routes.effects:http_effect_veto",
            "src.http_routes.effects:_INACTIVE_IDENTITY_STATUSES",
            "src.agent_loop_detection:policy_actuation_posture",
            "src.mcp_handlers.identity.session:recertify_strong_tier",
            "src.db.mixins.identity:fetch_identity_effect_veto_state",
        ),
    ),
    StopPath(
        name="Archived, deleted or disabled identity",
        trigger=(
            "The identity's status is `archived` (manual archive or orphan "
            "sweep), `deleted` or `disabled`."
        ),
        stops=(
            "Check-ins, new shared-memory entries, calls that require a "
            "registered agent, and governed effects."
        ),
        under_observe="Enforced.",
        under_enforce="Enforced.",
        way_out=(
            "Archived: the same live process calls "
            "`start_session(resume=true)` with its `client_session_id`, which "
            "unarchives the same UUID. Deleted or disabled: "
            "`start_session(force_new=true)`, declaring `parent_agent_id` for "
            "lineage."
        ),
        symbols=(
            "src.mcp_handlers.support.agent_auth:require_registered_agent",
            "src.mcp_handlers.updates.phases:handle_onboarding_and_resume",
            "src.agent_loop_detection:validate_update_admission_async",
        ),
    ),
    StopPath(
        name="Strict identity",
        trigger=(
            "A required tool call whose identity the server inferred "
            "(transport fingerprint, pin, injected session id), or a "
            "centralized-gate required tool call whose identity was derived "
            "from a connection-scoped `Mcp-Session-Id` header instead of "
            "per-process caller proof (handler-owned check-ins and knowledge "
            "writes check `proof_origin == \"server_inferred\"` and preserve "
            "cold `Mcp-Session-Id` compatibility); an auto-mint path; or, on "
            "a check-in, an unreadable agent registry. On by default; "
            "`STRICT_IDENTITY_REQUIRED` set to 0, false, no or off turns it off."
        ),
        stops="That call, or the auto-mint. Pre-onboard reads are not affected.",
        under_observe="Enforced.",
        under_enforce="Enforced.",
        way_out=(
            "Pass the `client_session_id` returned by "
            "`start_session(force_new=true)` on the call."
        ),
        symbols=(
            "src.mcp_handlers.identity_bootstrap:is_strict_identity_required",
            "src.mcp_handlers.identity_bootstrap:inferred_binding_refusal_payload",
            "src.mcp_handlers.identity_bootstrap:inferred_binding_gate_refusal",
            "src.mcp_handlers.identity_bootstrap:is_exempt_from_caller_proof",
            "src.mcp_handlers.middleware.identity_step:enforce_caller_proven_identity",
            "src.services.http_tool_service:_inferred_binding_refusal_or_none",
        ),
    ),
    StopPath(
        name="Authentication and tokens",
        trigger=(
            "A missing or invalid credential: the MCP bearer "
            "(`UNITARES_MCP_BEARER_TOKENS`), the REST token "
            "(`UNITARES_HTTP_API_TOKEN`, or a bearer under "
            "`UNITARES_REST_STRICT`), agent ownership on a check-in, or the "
            "`X-Unitares-Operator` token on operator-only tools."
        ),
        stops="The call.",
        under_observe="Enforced.",
        under_enforce="Enforced.",
        way_out="Present the right credential, or bind as the agent.",
        symbols=(
            "src.http_routes.access:_check_http_auth",
            "src.mcp_listen_config:check_mcp_bearer",
            "src.agent_identity_auth:verify_agent_ownership",
            "src.mcp_handlers.identity.operator:is_operator_caller",
        ),
    ),
    StopPath(
        name="Rate limits",
        trigger=(
            "More than 60 non-read tool calls a minute or 1000 an hour in one "
            "caller bucket (bound agent, else transport fingerprint); any "
            "`agent(action='list')` call after 20 in 60 s across all callers; "
            "more than 20 new knowledge-graph entries an hour from one agent."
        ),
        stops=(
            "The call. Reads and pre-onboarding reads skip the general "
            "limiter, except `knowledge(action='get', "
            "include_response_chain=true)` and `knowledge(action='details', "
            "include_response_chain=true)`, which are charged: per bound "
            "identity, or for unbound callers one shared bucket that any of "
            "them can exhaust. Knowledge-graph updates are not budgeted."
        ),
        under_observe="Enforced.",
        under_enforce="Enforced.",
        way_out="Wait for the window to pass.",
        symbols=(
            "src.rate_limiter:get_rate_limiter",
            "src.rate_limiter:RateLimiter",
            "src.mcp_handlers.middleware.rate_limit_step:check_rate_limit",
            "src.mcp_handlers.middleware.rate_limit_step:_is_response_chain_read",
            "src.mcp_handlers.middleware.rate_limit_step:_response_chain_rate_bucket",
            "src.storage.kg_write_budget:DEFAULT_STORES_PER_HOUR",
            "src.storage.kg_write_budget:check_store_budget",
        ),
    ),
    StopPath(
        name="High or critical finding severity",
        trigger=(
            "A shared-memory write at severity `high` or `critical`, or an "
            "update that raises or lowers to or from one, without a "
            "registered, caller-proven writer that owns the agent; or a "
            "non-owner editing content fields of such a finding."
        ),
        stops="That write. Low and medium writes can use an anonymous writer.",
        under_observe="Enforced.",
        under_enforce="Enforced.",
        way_out="Bind as a registered agent with `client_session_id`.",
        symbols=(
            "src.mcp_handlers.knowledge.mutation_helpers:_store_needs_registered_writer",
            "src.mcp_handlers.knowledge.validation_helpers:_authorize_store_discovery",
            "src.mcp_handlers.knowledge.validation_helpers:_effective_update_severity",
        ),
    ),
    StopPath(
        name="Void-state recovery block",
        trigger="The agent's monitor reports an active void.",
        stops=(
            "`self_recovery` quick and review, and `operator_resume_agent` "
            "even with `force`. It refuses nothing else by itself."
        ),
        under_observe="Enforced.",
        under_enforce="Enforced.",
        way_out=(
            "The pause's other exits: expiry, a resolved dialectic review, or "
            "`agent(action='resume')` with the operator token, none of which "
            "reads the void."
        ),
        symbols=(
            "src.mcp_handlers.lifecycle.self_recovery:assess_recovery_safety",
            "src.mcp_handlers.lifecycle.self_recovery:handle_quick_resume",
            "src.mcp_handlers.lifecycle.operations:handle_self_recovery_review",
            "src.mcp_handlers.lifecycle.self_recovery:handle_operator_resume_agent",
            "src.mcp_handlers.lifecycle.operations:handle_resume_agent",
        ),
    ),
    StopPath(
        name="Loop cooldown",
        trigger=(
            "The agent's recent check-ins match a loop rule: rapid-fire "
            "updates, a rapid update pattern, recursive rejects, or a decision "
            "loop."
        ),
        stops="Under enforce, check-ins for the cooldown.",
        under_observe=(
            "Advice only: the incident is recorded with `advisory: true` and "
            "returned as a warning, the check-in proceeds, and no cooldown is "
            "set. A cooldown left from enforce is not applied."
        ),
        under_enforce=(
            "The check-in is refused and a cooldown is set: 5 s for rapid-fire, "
            "15 s for a rapid update pattern or recursive rejects, 30 s "
            "otherwise."
        ),
        way_out="Wait out the cooldown. `operator_resume_agent` also clears it.",
        symbols=(
            "src.agent_loop_detection:detect_loop_pattern",
            "src.agent_loop_detection:validate_update_admission_async",
            "src.loop_rules:evaluate_loop_rules",
        ),
    ),
    StopPath(
        name="Dialectic conditions",
        trigger="A resolved dialectic review stored conditions on the agent.",
        stops=(
            "Nothing is refused. `complexity_limit` caps the reported "
            "complexity before the EISV step; `risk_target` turns a check-in "
            "whose risk exceeds the target into `proceed` / `guide` with a "
            "warning; `coherence_target` is retired; `monitoring_duration` "
            "expires the others."
        ),
        under_observe="Applied; never pauses.",
        under_enforce="Applied; never pauses.",
        way_out="Conditions expire after their `monitoring_duration`.",
        symbols=(
            "src.mcp_handlers.dialectic.enforcement:enforce_complexity_limit",
            "src.mcp_handlers.dialectic.enforcement:enforce_post_ode_conditions",
        ),
    ),
)
