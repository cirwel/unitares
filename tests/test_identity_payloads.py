import json

import pytest

from src.services.identity_payloads import (
    build_identity_response_context,
    build_identity_diag_payload,
    build_identity_signature_payload,
    build_identity_response_data,
    build_onboard_response_data,
)


def test_build_identity_response_data_verbose_includes_continuity_context():
    payload = build_identity_response_data(
        agent_uuid="uuid-123",
        agent_id="agent-123",
        display_name="Tester",
        client_session_id="sess-123",
        continuity_source="client_session_id",
        continuity_support={"enabled": True},
        continuity_token="token-abc",
        identity_status="resumed",
        identity_resolution_outcome="resumed",
        model_type="gpt",
        resumed=True,
        session_continuity=None,
        verbose=True,
    )

    assert payload["agent_id"] == "agent-123"
    assert payload["identity_resolution_outcome"] == "resumed"
    assert payload["continuity_token"] == "token-abc"
    assert payload["session_continuity"]["continuity_token"] == "token-abc"
    assert payload["quick_reference"]["for_path0_ownership_proof"] == "token-abc"
    assert payload["identity_assurance"]["tier"] == "strong"
    assert payload["identity_context"]["identity_is"] == "uuid"
    assert payload["identity_context"]["label_is"] == "social_or_cosmetic"
    assert payload["identity_context"]["harness_is"] == "context_not_identity_proof"
    assert payload["identity_context"]["continuity_claim"] == "resumed_by_explicit_session"
    # Doctrine: KG keys on agent_id, never on the cosmetic display_name.
    # The previous `display_name or agent_id` fallback leaked the cosmetic
    # label into a functional key path.
    assert payload["quick_reference"]["for_knowledge_graph"] == "agent-123"


def test_quick_reference_does_not_fall_back_to_display_name_for_kg():
    payload = build_identity_response_data(
        agent_uuid="uuid-xyz",
        agent_id="agent-xyz",
        display_name="CosmeticLabel",
        client_session_id="sess-xyz",
        continuity_source="client_session_id",
        continuity_support={"enabled": False},
        continuity_token=None,
        identity_status="active",
        model_type=None,
        resumed=None,
        session_continuity=None,
        verbose=True,
    )
    assert payload["quick_reference"]["for_knowledge_graph"] == "agent-xyz"
    assert payload["quick_reference"]["for_knowledge_graph"] != "CosmeticLabel"


def test_build_identity_diag_payload_keeps_fast_path_shape_consistent():
    payload = build_identity_diag_payload(
        agent_uuid="uuid-123",
        agent_id="agent-123",
        display_name="Tester",
        client_session_id="sess-123",
        continuity_source="client_session_id",
        continuity_support={"enabled": True},
        continuity_token="token-abc",
        identity_status="archived",
    )

    assert payload["identity_status"] == "archived"
    assert payload["bound_identity"]["uuid"] == "uuid-123"
    assert payload["continuity_token"] == "token-abc"
    assert payload["identity_context"]["registry"]["uuid"] == "uuid-123"
    assert payload["identity_context"]["label"]["is_identity_key"] is False


def test_build_identity_diag_payload_includes_principal_when_present(monkeypatch):
    """Regression: the diag fast-path folded in a derived principal but
    assigned it to `response_data` (a name from the sibling builder) instead
    of `payload`, raising NameError for any agent with a principal. Patch the
    lookup to return one and assert the payload carries it without raising."""
    monkeypatch.setattr(
        "src.services.identity_payloads._principal_lookup",
        lambda uuid: {"principal_id": "P-1", "role": "advisory"},
    )
    payload = build_identity_diag_payload(
        agent_uuid="uuid-123",
        agent_id="agent-123",
        display_name="Tester",
        client_session_id="sess-123",
        continuity_source="client_session_id",
        continuity_support={"enabled": True},
        continuity_token="token-abc",
        identity_status="resumed",
    )
    assert payload["principal"] == {"principal_id": "P-1", "role": "advisory"}


def test_build_onboard_response_data_includes_thread_and_workflow_when_verbose():
    payload = build_onboard_response_data(
        agent_uuid="uuid-123",
        response_agent_id="agent-123",
        agent_label="Tester",
        stable_session_id="sess-123",
        is_new=True,
        force_new=False,
        client_hint="chatgpt",
        was_archived=False,
        trajectory_result={"genesis_stored": True},
        parent_agent_id=None,
        thread_context={
            "is_root": True,
            "thread_id": "thread-1234567890",
            "position": 1,
            "honest_message": "Root node",
        },
        verbose=True,
        continuity_source="continuity_token",
        identity_resolution_outcome="minted_after_resume_miss",
        continuity_support={"enabled": True},
        continuity_token="token-abc",
        system_activity={"agents": {"active": 1}},
        tool_mode_info={"current_mode": "lite"},
        model_type="gpt-5.6-sol",
    )

    assert payload["continuity_token"] == "token-abc"
    assert payload["identity_resolution_outcome"] == "minted_after_resume_miss"
    assert payload["identity_assurance"]["tier"] == "strong"
    assert payload["identity_context"]["continuity_claim"] == "fresh_uuid_minted_after_resume_miss"
    assert payload["identity_context"]["harness_context"]["harness_type"] == "chatgpt"
    assert payload["identity_context"]["harness_context"]["model"] == "gpt-5.6-sol"
    assert payload["identity_context"]["harness_context"]["runtime_provenance"][
        "model"
    ]["source"] == "caller_declared"
    assert payload["thread_context"]["thread_id"] == "thread-1234567890"
    assert payload["workflow"]["step_1"] == "Copy client_session_id from above"
    assert payload["tool_mode"]["current_mode"] == "lite"
    assert payload["trajectory"]["trust_tier"]["tier"] == 1


def test_identity_response_context_distinguishes_uuid_label_harness_and_assurance():
    context = build_identity_response_context(
        agent_uuid="uuid-registry",
        agent_id="Gpt_5_Codex_20260506",
        display_name="Mnemos",
        session_resolution_source="pinned_onboard_session",
        identity_status="resumed",
        identity_resolution_outcome="resumed",
        client_hint="codex-cli",
        model_type="gpt-5.5",
    )

    assert context["schema"] == "s22.identity_response.v1"
    assert context["registry"] == {
        "uuid": "uuid-registry",
        "role": "registry_anchor",
        "is_identity_key": True,
    }
    assert context["public_handle"]["agent_id"] == "Gpt_5_Codex_20260506"
    assert context["public_handle"]["is_identity_key"] is False
    assert context["label"]["display_name"] == "Mnemos"
    assert context["label"]["is_identity_key"] is False
    assert context["harness_context"]["harness_type"] == "codex-cli"
    assert context["harness_context"]["model"] == "gpt-5.5"
    assert context["harness_context"]["is_identity_proof"] is False
    assert context["harness_context"]["is_verdict_authority"] is False
    assert context["harness_context"]["is_policy_dispatch_key"] is False
    # Both model and harness were caller-declared, so the full field-by-field
    # detail is worth the bytes.
    assert context["harness_context"]["runtime_provenance"]["model"]["source"] == "caller_declared"


def test_identity_response_context_trims_uninformative_runtime_provenance():
    """No model_type or client_hint given: every model/harness/adapter
    identifier is unavailable, so the nested field-by-field skeleton (mostly
    "unavailable"/"not_exposed" noise) collapses to a compact marker instead
    of the full envelope. The flattened harness_type/model fields on
    harness_context are unaffected — only the redundant nested detail shrinks.
    """
    context = build_identity_response_context(
        agent_uuid="uuid-bare",
        agent_id="Claude_20260824",
        display_name="claude_code-claude_79305dbd",
        session_resolution_source="ip_ua_fingerprint",
        identity_status=None,
        identity_resolution_outcome="minted_force_new",
    )

    assert context["harness_context"]["harness_type"] == "unknown"
    assert context["harness_context"]["model"] is None
    assert context["harness_context"]["runtime_provenance"] == {
        "schema": "s22.runtime_provenance.v1",
        "record_status": "captured",
        "available": False,
        "note": (
            "No model/harness/adapter identifier was reported for this call; "
            "full field-by-field detail omitted."
        ),
    }


def test_identity_response_context_keeps_full_provenance_on_rejected_value():
    """A rejected/sanitized value (e.g. a secret-bearing model identifier)
    still yields identifier=None, same as a genuinely absent value -- but
    the *reason* differs (redacted_sensitive_value vs. not_exposed) and that
    distinction must survive. Collapsing this to the same "nothing was
    reported" marker as the bare case would hide a real rejection reason an
    operator needs to see.
    """
    context = build_identity_response_context(
        agent_uuid="uuid-rejected",
        agent_id="Claude_20260824",
        display_name=None,
        session_resolution_source="ip_ua_fingerprint",
        identity_status=None,
        model_type="sk-abcdef1234567890",  # looks like an API key -> redacted
    )

    runtime_provenance = context["harness_context"]["runtime_provenance"]
    assert runtime_provenance.get("available") is not False
    assert runtime_provenance["model"]["identifier"] is None
    assert runtime_provenance["model"]["missing_reason"] == "redacted_sensitive_value"


def test_identity_response_context_keeps_full_provenance_on_oversized_value():
    """Same principle for an oversized value: value_too_long is a rejection
    reason, not "nothing was reported", and must not be swallowed."""
    context = build_identity_response_context(
        agent_uuid="uuid-oversized",
        agent_id="Claude_20260824",
        display_name=None,
        session_resolution_source="ip_ua_fingerprint",
        identity_status=None,
        client_hint="x" * 200,
    )

    runtime_provenance = context["harness_context"]["runtime_provenance"]
    assert runtime_provenance.get("available") is not False
    assert runtime_provenance["harness"]["type"] is None
    assert runtime_provenance["harness"]["missing_reason"] == "value_too_long"


def test_identity_response_context_keeps_full_provenance_when_only_harness_known():
    """Partial information (harness type known, model unknown) still counts
    as informative — the trim only fires when nothing at all was reported."""
    context = build_identity_response_context(
        agent_uuid="uuid-partial",
        agent_id="Claude_20260824",
        display_name=None,
        session_resolution_source="explicit_client_session_id",
        identity_status=None,
        client_hint="claude_code",
    )

    runtime_provenance = context["harness_context"]["runtime_provenance"]
    assert runtime_provenance.get("available") is not False
    assert runtime_provenance["harness"]["type"] == "claude_code"
    assert runtime_provenance["model"]["identifier"] is None


# -- agent_signature stays contract-complete while shedding bulk ----------
#
# Dogfood 2026-08-24: the signature rides on EVERY response, successes and
# plain validation errors alike, and no response_mode reaches the error path.
# The trim therefore has to come from the envelope itself -- but the ontology
# in it is load-bearing, not decoration: unitares-governance-plugin's
# scripts/audit_identity_contract.py hard-errors on a missing agent_id_is and
# cross-checks the flat uuid/agent_id/display_name fields against the nested
# registry/public_handle/label blocks. These pin that what was removed is only
# the field-by-field provenance record, and that everything the contract
# reads survived.

CONTRACT_KEYS = ("schema", "agent_id_is", "registry", "public_handle", "label")
# What the compact (routine) signature keeps: the auditor needs schema and
# agent_id_is, and continuity_claim is per-call signal.
COMPACT_CONTEXT_KEYS = (
    "schema",
    "identity_is",
    "label_is",
    "agent_id_is",
    "harness_is",
    "continuity_claim",
    "detail",
)


def _sig(**overrides):
    kwargs = dict(
        agent_uuid="uuid-sig",
        agent_id="Codex_20260622",
        display_name="codex-dispatch",
        label_source="claimed",
        session_resolution_source="explicit_client_session_id",
        client_hint="codex",
        proof_origin="caller_asserted",
    )
    kwargs.update(overrides)
    return build_identity_signature_payload(**kwargs)


def _full_sig(**overrides):
    """A signature that is not routine, so it keeps the full record.

    A server-inferred binding is weak proof, which is exactly the case the
    full ontology exists to explain.
    """
    overrides.setdefault("proof_origin", "server_inferred")
    return _sig(**overrides)


def test_signature_keeps_every_field_the_contract_auditor_reads():
    """The plugin auditor treats a missing agent_id_is as a hard violation."""
    context = _full_sig()["identity_context"]

    for key in CONTRACT_KEYS:
        assert key in context, f"{key} is read by the plugin identity-contract auditor"
    assert context["agent_id_is"] == "public_structured_handle"
    assert context["registry"]["uuid"] == "uuid-sig"
    assert context["public_handle"]["agent_id"] == "Codex_20260622"
    assert context["label"]["display_name"] == "codex-dispatch"


def test_signature_keeps_the_per_call_continuity_claim():
    """continuity_claim is computed per call, not static -- it must survive.

    It is the tell for a discontinuity (fresh mint after a resume miss,
    reactivated archive, heuristic fallback), so trimming it would drop
    signal, not repetition.
    """
    assert _sig()["identity_context"]["continuity_claim"] == "resumed_by_explicit_session"
    minted = _sig(
        session_resolution_source="unknown",
        identity_resolution_outcome="minted_force_new",
    )
    assert minted["identity_context"]["continuity_claim"] == "fresh_uuid_minted_by_force_new"


def test_signature_stubs_the_provenance_record_but_keeps_the_flat_fields():
    """Only the field-by-field record goes; harness/model context stays."""
    harness = _full_sig()["identity_context"]["harness_context"]

    assert harness["harness_type"] == "codex"
    for key in ("harness_version", "model", "model_provider"):
        assert key in harness
    provenance = harness["runtime_provenance"]
    assert provenance["schema"] == "s22.runtime_provenance.v1"
    # The detail is genuinely gone, not merely renamed.
    assert "model" not in provenance
    assert provenance["detail"] == "omitted"


def test_omitted_provenance_is_not_reported_as_unavailable():
    """Two different states must not share one flag.

    "nothing was reported" (available=False, #1872's case) and "something was
    reported but is not inlined in this envelope" are different. Reusing
    available=False for the second would make the response fail toward a wrong
    label instead of toward "unknown".
    """
    omitted = _full_sig()["identity_context"]["harness_context"]["runtime_provenance"]
    assert "available" not in omitted

    nothing_reported = build_identity_response_context(
        agent_uuid="uuid-sig",
        agent_id="Codex_20260622",
        display_name="codex-dispatch",
        session_resolution_source="explicit_client_session_id",
        identity_status=None,
        provenance_detail=False,
    )["harness_context"]["runtime_provenance"]
    assert nothing_reported["available"] is False
    assert "detail" not in nothing_reported


def test_a_rejected_value_survives_provenance_suppression():
    """#1872 kept rejection reasons deliberately; this must not undo that.

    A reason other than "not_exposed" means something WAS sent and got
    rejected, which is diagnostic information -- so the full record is
    retained regardless of provenance_detail.
    """
    context = build_identity_response_context(
        agent_uuid="uuid-sig",
        agent_id="Codex_20260622",
        display_name="codex-dispatch",
        session_resolution_source="explicit_client_session_id",
        identity_status=None,
        client_hint="codex",
        model_type="x" * 5000,
        provenance_detail=False,
    )
    provenance = context["harness_context"]["runtime_provenance"]

    assert "model" in provenance, "the rejection diagnostic was collapsed away"
    assert provenance["model"]["missing_reason"] == "value_too_long"


def test_default_still_builds_the_full_provenance_record():
    """identity()/onboard() keep the default, so their contract is unchanged.

    This pins the builder default only -- it does not exercise the identity()
    handler, and the stub deliberately does not promise that a bare identity()
    call reproduces a suppressed record (it forwards the caller's current
    model_type rather than the stored one).
    """
    context = build_identity_response_context(
        agent_uuid="uuid-sig",
        agent_id="Codex_20260622",
        display_name="codex-dispatch",
        session_resolution_source="explicit_client_session_id",
        identity_status=None,
        client_hint="codex",
    )
    provenance = context["harness_context"]["runtime_provenance"]
    assert provenance.get("available") is not False
    assert provenance["harness"]["type"] == "codex"


def test_signature_carries_exactly_one_assurance_block():
    """It was emitted nested AND mirrored at the top; the top copy stays.

    response_base._neutral_denial_signature reads the top-level one, so that
    is the copy that has to survive.
    """
    payload = _sig()

    assert "identity_assurance" in payload
    assert "identity_assurance" not in payload["identity_context"]


def test_signature_assurance_matches_the_full_context_computation():
    """Dropping the nested copy must not change the binding-strength claim."""
    for origin, expected_tier in (("caller_asserted", "strong"), ("server_inferred", "weak")):
        payload = _sig(proof_origin=origin)
        context = build_identity_response_context(
            agent_uuid="uuid-sig",
            agent_id="Codex_20260622",
            display_name="codex-dispatch",
            session_resolution_source="explicit_client_session_id",
            identity_status=None,
            client_hint="codex",
            proof_origin=origin,
        )
        full = context["identity_assurance"]
        if expected_tier == "strong":
            # The routine signature keeps a subset; every kept value must
            # still be the full computation's value.
            for key, value in payload["identity_assurance"].items():
                assert full[key] == value
        else:
            assert payload["identity_assurance"] == full
        assert payload["identity_assurance"]["tier"] == expected_tier


def test_signature_is_materially_smaller_than_the_untrimmed_form():
    """Regression guard on the reason this exists.

    Measured 2026-08-24 for a claude_code caller: 2,651 bytes before, 1,671
    after. The assertion pins the direction and rough magnitude, not the exact
    counts, so unrelated field additions do not fail it while a silent
    re-expansion of the provenance record does.
    """
    payload = _sig(client_hint="claude_code")
    untrimmed = dict(payload)
    untrimmed["identity_context"] = build_identity_response_context(
        agent_uuid="uuid-sig",
        agent_id="Codex_20260622",
        display_name="codex-dispatch",
        session_resolution_source="explicit_client_session_id",
        identity_status=None,
        client_hint="claude_code",
        proof_origin="caller_asserted",
    )

    trimmed_size = len(json.dumps(payload))
    untrimmed_size = len(json.dumps(untrimmed))
    assert trimmed_size < untrimmed_size
    assert untrimmed_size - trimmed_size > 500


def test_identity_signature_payload_uses_s22_contract():
    payload = build_identity_signature_payload(
        agent_uuid="uuid-sig",
        agent_id="Codex_20260622",
        display_name="codex-dispatch",
        label_source="claimed",
        session_resolution_source="explicit_client_session_id",
        proof_origin="server_inferred",
    )

    assert payload["uuid"] == "uuid-sig"
    assert payload["agent_id"] == "Codex_20260622"
    assert payload["structured_agent_id"] == "Codex_20260622"
    assert payload["display_name"] == "codex-dispatch"
    assert payload["label_source"] == "claimed"
    assert payload["identity_context"]["schema"] == "s22.identity_response.v1"
    assert payload["identity_context"]["registry"]["uuid"] == "uuid-sig"
    assert payload["identity_context"]["public_handle"]["agent_id"] == "Codex_20260622"
    assert payload["identity_context"]["label"]["display_name"] == "codex-dispatch"
    # A server-inferred binding is never strong (#679), which is why it keeps
    # the full record; the routine strong form is pinned by
    # test_routine_signature_is_compact.
    assert payload["identity_assurance"]["tier"] == "weak"


# ── #679: server-injected fingerprint must not be laundered into strong ──
#
# On the stateless streamable transport (claude.ai remote connector), the
# typed wrapper injects `signals.ip_ua_fingerprint` as `client_session_id`
# when the caller omits one. Resolution then labels it
# `explicit_client_session_id` (a strong source). The write-path assurance
# (`phases._compute_identity_assurance`) already downgrades server-inferred
# bindings to weak via proof_origin; these tests pin the SAME honesty into
# the identity()/onboard RESPONSE assurance so the two surfaces agree.


def test_injected_explicit_csid_is_downgraded_to_weak_in_response():
    context = build_identity_response_context(
        agent_uuid="uuid-1",
        agent_id="agent-1",
        display_name=None,
        session_resolution_source="explicit_client_session_id",
        identity_status="resumed",
        proof_origin="server_inferred",
    )
    assurance = context["identity_assurance"]
    assert assurance["tier"] == "weak"
    assert assurance["score"] == 0.35
    assert assurance["caller_proven"] is False
    assert assurance["proof_origin"] == "server_inferred"


def test_server_inferred_overrides_even_a_strong_source_label():
    """proof_origin is authoritative over the source label — a strong label
    (mcp_session_id) resolved by server inference is still weak."""
    context = build_identity_response_context(
        agent_uuid="uuid-2",
        agent_id="agent-2",
        display_name=None,
        session_resolution_source="mcp_session_id",
        identity_status="resumed",
        proof_origin="server_inferred",
    )
    assert context["identity_assurance"]["tier"] == "weak"


def test_caller_asserted_explicit_csid_stays_strong():
    context = build_identity_response_context(
        agent_uuid="uuid-3",
        agent_id="agent-3",
        display_name=None,
        session_resolution_source="explicit_client_session_id",
        identity_status="resumed",
        proof_origin="caller_asserted",
    )
    assurance = context["identity_assurance"]
    assert assurance["tier"] == "strong"
    assert assurance["caller_proven"] is True


def test_unknown_proof_origin_leaves_tier_unchanged_backward_compat():
    """Legacy callers that don't thread provenance keep today's behavior
    (fail-open) — an explicit source with no proof_origin stays strong."""
    context = build_identity_response_context(
        agent_uuid="uuid-4",
        agent_id="agent-4",
        display_name=None,
        session_resolution_source="explicit_client_session_id",
        identity_status="resumed",
    )
    assurance = context["identity_assurance"]
    assert assurance["tier"] == "strong"
    assert assurance["caller_proven"] is False
    assert assurance["proof_origin"] == "unknown"


def test_onboard_response_threads_server_inferred_downgrade():
    """End-to-end through the onboard builder: an injected CSID surfaces as
    weak in the onboard() response identity_assurance."""
    payload = build_onboard_response_data(
        agent_uuid="uuid-5",
        response_agent_id="agent-5",
        agent_label=None,
        stable_session_id="sess-5",
        is_new=False,
        force_new=False,
        client_hint="claude",
        was_archived=False,
        trajectory_result=None,
        parent_agent_id=None,
        thread_context=None,
        verbose=False,
        continuity_source="explicit_client_session_id",
        continuity_support={"enabled": False},
        continuity_token=None,
        system_activity=None,
        tool_mode_info=None,
        proof_origin="server_inferred",
    )
    assert payload["identity_assurance"]["tier"] == "weak"


# ── #732: assurance carries a how_to_strengthen breadcrumb for non-strong ──


def test_strong_assurance_has_no_strengthen_breadcrumb():
    """A caller-proven strong binding needs no action — the breadcrumb is
    omitted so the assurance block stays lean."""
    context = build_identity_response_context(
        agent_uuid="uuid-s",
        agent_id="agent-s",
        display_name=None,
        session_resolution_source="explicit_client_session_id",
        identity_status="resumed",
        proof_origin="caller_asserted",
    )
    assurance = context["identity_assurance"]
    assert assurance["tier"] == "strong"
    assert "how_to_strengthen" not in assurance


def test_weak_server_inferred_assurance_explains_how_to_reach_strong():
    """A weak server-inferred binding leads with the ordinary session path."""
    context = build_identity_response_context(
        agent_uuid="uuid-w",
        agent_id="agent-w",
        display_name=None,
        session_resolution_source="server_inferred_binding",
        identity_status="resumed",
        proof_origin="server_inferred",
    )
    assurance = context["identity_assurance"]
    assert assurance["tier"] == "weak"
    hint = assurance["how_to_strengthen"]
    assert "server-inferred" in hint
    assert "client_session_id" in hint
    assert "continuity_token" in hint
    assert hint.index("client_session_id") < hint.index("continuity_token")
    assert "ordinary tool calls" in hint


def test_medium_assurance_breadcrumb_points_at_explicit_session():
    context = build_identity_response_context(
        agent_uuid="uuid-m",
        agent_id="agent-m",
        display_name=None,
        session_resolution_source="pinned_onboard_session",
        identity_status="resumed",
    )
    assurance = context["identity_assurance"]
    assert assurance["tier"] == "medium"
    hint = assurance["how_to_strengthen"]
    assert "continuity_token" in hint
    assert "client_session_id" in hint
    assert hint.index("client_session_id") < hint.index("continuity_token")


def test_how_to_strengthen_read_and_write_paths_stay_in_parity():
    """The read-path (identity_payloads) and write-path (updates.phases)
    breadcrumbs are mirrored by contract — guard against drift."""
    from src.services.identity_payloads import _how_to_strengthen as read_path
    from src.mcp_handlers.updates.phases import _how_to_strengthen as write_path

    cases = [
        ("strong", "continuity_token", None),
        ("medium", "pinned_onboard_session", None),
        ("weak", "ip_ua_fingerprint", "server_inferred"),
        ("weak", "unknown", None),
    ]
    for tier, source_key, proof_origin in cases:
        assert read_path(tier, source_key, proof_origin) == write_path(
            tier, source_key, proof_origin
        )


# ── #1710: ordinary continuity leads with client_session_id ──


def test_onboard_session_continuity_instruction_leads_with_client_session_id():
    """Routine calls use the in-session binding; token replay is exceptional."""
    payload = build_onboard_response_data(**_onboard_kwargs())
    instruction = payload["session_continuity"]["instruction"]
    assert "client_session_id" in instruction
    assert "continuity_token" in instruction
    assert instruction.index("client_session_id") < instruction.index("continuity_token")
    assert "do not attach continuity_token" in instruction
    assert payload["session_continuity"]["continuity_token"] == "token-min"


def test_onboard_next_calls_thread_client_session_id_not_continuity_token():
    """Copyable ordinary-call templates never encourage bearer-token replay."""
    payload = build_onboard_response_data(**_onboard_kwargs())
    for call in payload["next_calls"]:
        args_full = call["args_full"]
        assert args_full.get("client_session_id") == "sess-min"
        assert "continuity_token" not in args_full


def test_fresh_mint_weak_binding_is_framed_as_baseline_not_deficiency():
    """A fresh weak baseline points to the ordinary session binding first."""
    payload = build_onboard_response_data(
        **_onboard_kwargs(
            is_new=True,
            force_new=True,
            continuity_source="unknown",  # fresh mint has no prior proof → weak
            response_mode="minimal",
        )
    )
    assurance = payload["identity_assurance"]
    assert assurance["tier"] != "strong"
    assert assurance["baseline"] == "fresh_identity"
    assert "not a deficiency" in assurance["baseline_note"]
    assert "client_session_id" in assurance["how_to_strengthen"]
    assert "continuity_token" in assurance["how_to_strengthen"]
    assert assurance["how_to_strengthen"].index("client_session_id") < (
        assurance["how_to_strengthen"].index("continuity_token")
    )


# ── #734: onboard response_mode="minimal" lean envelope ──


def _onboard_kwargs(**overrides):
    base = dict(
        agent_uuid="uuid-min",
        response_agent_id="agent-min",
        agent_label="Tester",
        stable_session_id="sess-min",
        is_new=True,
        force_new=False,
        client_hint="claude",
        was_archived=False,
        trajectory_result={"genesis_stored": True},
        parent_agent_id=None,
        thread_context=None,
        verbose=True,
        continuity_source="client_session_id",
        continuity_support={"enabled": True},
        continuity_token="token-min",
        system_activity={"agents": {"active": 1}},
        tool_mode_info={"current_mode": "lite"},
        identity_resolution_outcome="minted_fresh",
    )
    base.update(overrides)
    return base


def test_onboard_minimal_mode_drops_nested_ontology_and_verbose_extras():
    payload = build_onboard_response_data(**_onboard_kwargs(response_mode="minimal"))

    # Lean essentials present.
    assert payload["response_mode"] == "minimal"
    assert payload["uuid"] == "uuid-min"
    assert payload["agent_id"] == "agent-min"
    assert payload["client_session_id"] == "sess-min"
    assert payload["identity_assurance"]["tier"] == "strong"
    assert payload["identity_resolution_outcome"] == "minted_fresh"
    # next_step is self-sufficient and leads with the ordinary session binding.
    assert "client_session_id" in payload["next_step"]
    assert "continuity_token" in payload["next_step"]
    # Functional fields retained.
    assert payload["continuity_token"] == "token-min"

    # The nested ontology and verbose extras are dropped — this is the #734 win.
    assert "identity_context" not in payload
    assert "session_continuity" not in payload
    assert "next_calls" not in payload
    assert "workflow" not in payload
    assert "tool_mode" not in payload
    assert "system_activity" not in payload


@pytest.mark.parametrize("response_mode", ["minimal", "full"])
def test_onboard_response_surfaces_recorded_creation_origin(response_mode):
    payload = build_onboard_response_data(
        **_onboard_kwargs(
            response_mode=response_mode,
            onboard_origin="harness_backstop",
            onboard_origin_basis="explicit_argument",
        )
    )

    assert payload["onboard_origin"] == "harness_backstop"
    assert payload["onboard_origin_basis"] == "explicit_argument"
    assert "onboard_origin" not in payload["identity_assurance"]
    assert "onboard_origin_basis" not in payload["identity_assurance"]


def test_next_step_prefers_client_session_id_and_scopes_token_to_rebind():
    """The normal path is stable regardless of whether a rebind token exists."""
    full = build_onboard_response_data(**_onboard_kwargs())
    assert "client_session_id" in full["next_step"]
    assert "continuity_token" in full["next_step"]
    assert "identity(agent_uuid=" in full["next_step"]
    assert full["next_step"].index("client_session_id") < full["next_step"].index(
        "continuity_token"
    )
    minimal = build_onboard_response_data(**_onboard_kwargs(response_mode="minimal"))
    assert "client_session_id" in minimal["next_step"]
    assert "continuity_token" in minimal["next_step"]
    no_token = build_onboard_response_data(**_onboard_kwargs(continuity_token=None))
    assert "client_session_id" in no_token["next_step"]
    assert "continuity_token" not in no_token["next_step"]


def test_client_session_id_schema_does_not_call_it_a_token():
    from src.mcp_handlers.schemas.mixins import AgentIdentityMixin

    description = AgentIdentityMixin.model_json_schema()["properties"][
        "client_session_id"
    ]["description"]
    assert "binding identifier" in description
    assert "not a continuity_token" in description


def test_onboard_full_mode_is_unchanged_default():
    """Default (full) keeps the complete envelope byte-compatibly — the
    top-level assurance mirror and the nested ontology both remain."""
    payload = build_onboard_response_data(**_onboard_kwargs())
    assert "response_mode" not in payload  # full mode does not stamp the key
    assert payload["identity_context"]["identity_is"] == "uuid"
    assert payload["identity_assurance"]["tier"] == "strong"
    assert payload["session_continuity"]["client_session_id"] == "sess-min"


@pytest.mark.parametrize(
    ("lineage_fork", "parent", "lineage_state", "expected", "absent"),
    [
        (True, "other", "provisional", "A predecessor exists (position 7).", "does not make it your predecessor"),
        (False, None, "no_lineage_declared", "sharing a thread does not make it your predecessor", "A predecessor exists"),
        # A lineage spawn_reason with no parent (or a rejected one) still sets
        # the fork flag; with no edge the earlier node is only a neighbour.
        (True, None, "no_lineage_declared", "sharing a thread does not make it your predecessor", "A predecessor exists"),
        (True, None, "rejected_cross_role", "sharing a thread does not make it your predecessor", "A predecessor exists"),
        # A resume passes the request's parent (None) while thread_context was
        # built from the stored parent; the recorded state keeps the parent.
        (True, None, "confirmed", "A predecessor exists (position 7).", "does not make it your predecessor"),
        (True, None, None, "A predecessor exists (position 7).", "does not make it your predecessor"),
    ],
    ids=[
        "lineage-with-parent", "sibling", "lineage-flag-without-parent",
        "rejected-parent", "resume-confirmed", "resume-state-unread",
    ],
)
def test_onboard_welcome_names_predecessor_only_for_lineage_fork(
    lineage_fork, parent, lineage_state, expected, absent
):
    # A co-located earlier node is a sibling, not a predecessor: the welcome
    # line must not assert lineage the fork classification did not find.
    thread_context = {
        "is_root": False,
        "thread_id": "t-shared-fingerprint",
        "position": 9,
        "predecessor": {"uuid": "other", "position": 7, "label": "unrelated"},
        "identity_lineage_fork": lineage_fork,
        "honest_message": "msg",
    }
    payload = build_onboard_response_data(
        **_onboard_kwargs(
            thread_context=thread_context,
            response_mode="minimal",
            parent_agent_id=parent,
            lineage_state=lineage_state,
        )
    )
    assert expected in payload["welcome"]
    assert absent not in payload["welcome"]


def test_routine_signature_is_compact():
    """A caller-proven strong binding has nothing to explain.

    The nested registry/public_handle/label/harness blocks restate the flat
    fields beside them on every response, so the routine form drops them and
    keeps the role declarations the plugin auditor reads.
    """
    payload = _sig()

    assert payload["uuid"] == "uuid-sig"
    assert payload["agent_id"] == "Codex_20260622"
    assert payload["display_name"] == "codex-dispatch"
    context = payload["identity_context"]
    assert set(context) == set(COMPACT_CONTEXT_KEYS)
    assert context["schema"] == "s22.identity_response.v1"
    assert context["agent_id_is"] == "public_structured_handle"
    assert context["detail"] == "compact"
    assert payload["identity_assurance"] == {
        "tier": "strong",
        "caller_proven": True,
        "proof_origin": "caller_asserted",
        "session_source": "explicit_client_session_id",
    }
    assert len(json.dumps(payload)) < 600


def test_routine_signature_passes_the_plugin_auditor_rules():
    """Mirror of the gov-plugin audit_identity_contract agent_signature rules.

    A bound signature must carry an identity_context with the s22 schema and
    agent_id_is == public_structured_handle; cross-checks against the nested
    blocks only fire when those blocks are present.
    """
    payload = _sig()
    context = payload["identity_context"]
    assert payload["uuid"] and payload["agent_id"]
    assert isinstance(context, dict)
    assert context["schema"] == "s22.identity_response.v1"
    assert context["agent_id_is"] == "public_structured_handle"
    assert payload["agent_id"] == payload["structured_agent_id"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"proof_origin": "server_inferred"},
        {"proof_origin": None},
        {"session_resolution_source": "ip_ua_fingerprint", "proof_origin": None},
        {"model_type": "x" * 5000},
    ],
    ids=["server_inferred", "unknown_origin", "weak_source", "rejected_model_value"],
)
def test_abnormal_signature_keeps_the_full_record(overrides):
    """Weak, unproven or rejected-value signatures keep the explanation."""
    payload = _sig(**overrides)
    context = payload["identity_context"]

    assert "detail" not in context
    for key in CONTRACT_KEYS:
        assert key in context
    assert "reason" in payload["identity_assurance"]


def test_uuid_direct_resume_is_not_routine():
    """A UUID is copyable, so a strong UUID-direct resume keeps the full record."""
    payload = _sig(session_resolution_source="agent_uuid_direct")
    assert payload["identity_context"]["continuity_claim"] == "resumed_by_uuid_direct"
    assert "detail" not in payload["identity_context"]


@pytest.mark.parametrize(
    "outcome",
    ["minted_after_resume_miss"],
)
def test_discontinuity_keeps_the_full_record_even_when_strong(outcome):
    """A caller-proven strong binding that reports a discontinuity is not routine.

    Builder-level: the production signature caller (agent_auth) passes no
    identity_resolution_outcome, so on the wire a resume miss or reactivation
    surfaces in the start_session envelope (which keeps the whole onboard
    record for any mint that was not plain), not in agent_signature.
    """
    payload = _sig(identity_resolution_outcome=outcome)
    context = payload["identity_context"]

    assert payload["identity_assurance"]["tier"] == "strong"
    assert context["continuity_claim"] == "fresh_uuid_minted_after_resume_miss"
    assert "detail" not in context
    for key in CONTRACT_KEYS:
        assert key in context



@pytest.mark.parametrize("status", ["paused", "waiting_input"])
def test_archived_hold_retains_proven_reactivation_claim(status):
    payload = build_onboard_response_data(**_onboard_kwargs(
        is_new=False, was_archived=True, restored_status=status,
        identity_resolution_outcome="resumed", continuity_source="operator_token",
        proof_origin="caller_asserted",
    ))
    context = payload["identity_context"]
    assert context["identity_status"] == status
    assert context["continuity_claim"] == "resumed_archived_identity_reactivated"
    signature = dict(session_resolution_source="operator_token", identity_status=status, was_archived=True)
    assert _sig(**signature)["identity_context"]["detail"] == "compact"
    assert "detail" not in _full_sig(**signature)["identity_context"]
    # An ordinary held identity alone is no evidence of a committed reactivation.
    ordinary = _sig(session_resolution_source="operator_token", identity_status=status)
    assert ordinary["identity_context"]["continuity_claim"] == "heuristic_or_fallback_resolution"
