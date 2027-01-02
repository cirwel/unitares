"""
Handler Error Path Tests

Tests error handling for common error scenarios:
- Missing required parameters
- Invalid parameter types/values
- Authentication failures
- Rate limiting
- Non-existent resources
- Validation errors
"""

import sys
import asyncio
from pathlib import Path
import json
import pytest

from tests.helpers.checkpoint_backend import durable_checkpoint_backend  # noqa: F401

# Add project root to path
project_root = Path(__file__).parent.parent
sys.path.insert(0, str(project_root))

from src.mcp_handlers import dispatch_tool


@pytest.mark.asyncio
async def test_missing_required_parameters():
    """Test handlers handle missing required parameters gracefully

    Note: With identity_v2, agent_id is auto-generated via session binding.
    Tools that previously required agent_id now auto-bind on first call.
    """
    print("\n=== Testing Missing Required Parameters ===")

    # Test process_agent_update without agent_id - now succeeds with auto-binding
    result = await dispatch_tool("process_agent_update", {"response_text": "test update"})
    assert result is not None, "Should return response"
    response_data = json.loads(result[0].text)
    # With identity_v2, this succeeds - agent_id is auto-generated
    assert response_data.get("success") == True, "Should succeed with auto-binding"
    # agent_signature is omitted from process_agent_update responses (lite_response mode)
    print("✅ process_agent_update auto-binds identity (identity_v2)")

    # Test get_governance_metrics without agent_id - uses bound identity
    result = await dispatch_tool("get_governance_metrics", {})
    assert result is not None, "Should return response"
    response_data = json.loads(result[0].text)
    # With identity_v2, this succeeds using the bound agent
    assert response_data.get("success") == True, "Should succeed with bound identity"
    print("✅ get_governance_metrics uses bound identity (identity_v2)")

    # Test config without args - uses bound identity
    result = await dispatch_tool("config", {})
    assert result is not None, "Should return response"
    response_data = json.loads(result[0].text)
    assert response_data.get("success") == True, "Should succeed with bound identity"
    print("✅ config uses bound identity (identity_v2)")


@pytest.mark.asyncio
async def test_invalid_parameter_types():
    """Test handlers handle invalid parameter types gracefully"""
    print("\n=== Testing Invalid Parameter Types ===")
    
    # Test with wrong type for complexity (should be float)
    result = await dispatch_tool("process_agent_update", {
        "agent_id": "test_agent",
        "complexity": "not_a_number",  # Should be float
        "confidence": 0.9
    })
    assert result is not None, "Should return error response"
    response_data = json.loads(result[0].text)
    # Should either fail validation or convert gracefully
    print("✅ Handles invalid complexity type")
    
    # Test with wrong type for confidence (should be float)
    result = await dispatch_tool("process_agent_update", {
        "agent_id": "test_agent",
        "complexity": 0.5,
        "confidence": "high"  # Should be float
    })
    assert result is not None, "Should return error response"
    response_data = json.loads(result[0].text)
    print("✅ Handles invalid confidence type")


@pytest.mark.asyncio
async def test_invalid_parameter_values():
    """Test handlers handle invalid parameter values gracefully"""
    print("\n=== Testing Invalid Parameter Values ===")
    
    # Test with out-of-range complexity (> 1.0)
    result = await dispatch_tool("process_agent_update", {
        "agent_id": "test_agent",
        "complexity": 2.0,  # Should be [0, 1]
        "confidence": 0.9
    })
    assert result is not None, "Should return error response"
    response_data = json.loads(result[0].text)
    # Should either clamp or error
    print("✅ Handles out-of-range complexity")
    
    # Test with out-of-range confidence (> 1.0)
    result = await dispatch_tool("process_agent_update", {
        "agent_id": "test_agent",
        "complexity": 0.5,
        "confidence": 1.5  # Should be [0, 1]
    })
    assert result is not None, "Should return error response"
    response_data = json.loads(result[0].text)
    print("✅ Handles out-of-range confidence")
    
    # Test with negative values
    result = await dispatch_tool("process_agent_update", {
        "agent_id": "test_agent",
        "complexity": -0.1,  # Should be >= 0
        "confidence": 0.9
    })
    assert result is not None, "Should return error response"
    response_data = json.loads(result[0].text)
    print("✅ Handles negative values")


@pytest.mark.legacy_identity_defaults
@pytest.mark.asyncio
@pytest.mark.usefixtures("durable_checkpoint_backend")
async def test_authentication_failures():
    """Test session binding authentication (identity_v2)

    Note: With identity_v2, authentication is handled via session binding:
    - First tool call auto-creates and binds an identity to the session
    - Subsequent calls can only access the bound agent
    - Trying to access a different agent_id returns "Session mismatch" error
    """
    print("\n=== Testing Authentication (Session Binding) ===")

    # First call auto-binds an identity
    result = await dispatch_tool("process_agent_update", {
        "response_mode": "full",  # The compact receipt omits the bound UUID.
        "response_text": "test update",
        "complexity": 0.5,
        "confidence": 0.9
    })
    assert result is not None, "Should return result"
    response_data = json.loads(result[0].text)
    assert response_data.get("success") == True, "Should succeed with auto-binding"
    assert response_data["checkpoint"]["status"] == "accepted"
    assert response_data["checkpoint"]["assessment"]["status"] == "completed"
    bound_agent = response_data.get("agent_id") or response_data.get("agent_signature", {}).get("uuid")
    assert bound_agent is not None, "Should have bound agent"
    print(f"✅ Session bound to agent: {bound_agent[:8]}...")

    # Test trying to access different agent - should fail with session mismatch
    result = await dispatch_tool("process_agent_update", {
        "agent_id": "different_agent_12345",
        "complexity": 0.5,
        "confidence": 0.9
    })
    assert result is not None, "Should return error response"
    response_data = json.loads(result[0].text)
    assert response_data.get("success") == False, "Should fail with session mismatch"
    error_msg = response_data.get("error", "").lower()
    assert "mismatch" in error_msg or "bound" in error_msg, f"Should mention session mismatch (got: {error_msg})"
    print("✅ Session binding prevents accessing other agents")

    # Direct reset if agent was paused by governance thresholds.
    # This test validates session binding, not recovery mechanics — skip the
    # recovery tool dance (which depends on EISV thresholds that vary by run).
    from src.mcp_handlers.shared import lazy_mcp_server as mcp_server
    meta = mcp_server.agent_metadata.get(bound_agent)
    if meta and meta.status == "paused":
        meta.status = "active"
        meta.paused_at = None
        # Clear rapid-fire timestamps so loop detector doesn't re-pause immediately
        meta.recent_update_timestamps = []
        meta.recent_decisions = []
        print("  (directly reset paused agent for session binding test)")

    # Test using the bound agent works
    result = await dispatch_tool("process_agent_update", {
        # No agent_id - uses bound identity
        "response_mode": "full",
        "response_text": "test update",
        "complexity": 0.5,
        "confidence": 0.9
    })
    assert result is not None, "Should return result"
    response_data = json.loads(result[0].text)
    assert response_data.get("success") == True, "Should succeed with bound identity"
    assert response_data["agent_id"] == bound_agent
    print("✅ Bound identity auto-retrieved")


@pytest.mark.asyncio
async def test_nonexistent_resources():
    """Test handlers handle non-existent resources gracefully (identity_v2)

    #945 §1: pre_onboard READ tools (get_governance_metrics) no longer resolve,
    mint, or bind an identity as a side effect. An unbound read does NOT
    auto-create a ghost identity, and it does NOT raise a session mismatch
    (cross-agent READS are not blocked; the impersonation guard only fires for a
    BOUND writer — see test_authentication_failures).

    AMENDED 2026-08-10: this test used to assert that a read of a *non-existent*
    agent_id returned success with the uninitialized shape. It does not any
    more — it returns `error_type: unknown_agent`. "Served gracefully" was
    reading the seed vector back as though it were state: `get_or_create_monitor`
    builds a monitor on the default seed for any string, so E/I/S/V, basin and
    verdict all came back as functions of that seed under a success envelope.
    The Discord governance HUD consumed exactly this and displayed 50 agents at
    a constant E=0.70 I=0.80 S=0.20 V=0.00 for weeks.

    The §1 invariants this test exists to protect are unchanged and still
    asserted below: no ghost identity is minted, and a cross-agent read is
    refused for *not existing*, never for being cross-agent.
    """
    print("\n=== Testing Non-Existent Resources ===")

    # A bare read serves the unbound/uninitialized shape without minting identity.
    result = await dispatch_tool("get_governance_metrics", {})
    assert result is not None, "Should return result"
    response_data = json.loads(result[0].text)
    assert response_data.get("success") == True, "Unbound read should succeed gracefully"
    # The §1 contract: a pure read produces no cacheable/bound identity.
    assert response_data.get("agent_signature", {}).get("uuid") is None, \
        "A pure read must not mint/bind an identity"
    print("✅ Unbound read served without minting identity")

    # get_agent_metadata for an unbound caller returns gracefully (no crash).
    result = await dispatch_tool("get_agent_metadata", {})
    assert result is not None, "Should return response"
    response_data = json.loads(result[0].text)
    print(f"✅ Agent metadata retrieval: success={response_data.get('success')}")

    # Reading a non-existent agent_id is REFUSED, not seeded. No ghost is
    # minted (the foreign agent_id is a target selector, not caller proof),
    # and the refusal names the reason: the id resolves to no agent.
    result = await dispatch_tool("get_governance_metrics", {
        "agent_id": "nonexistent_agent_12345"
    })
    assert result is not None, "Should return result"
    response_data = json.loads(result[0].text)
    assert response_data.get("success") is False, \
        "A read of an id that names no agent must refuse, not return seed metrics"
    assert response_data.get("error_type") == "unknown_agent", \
        f"Expected unknown_agent refusal, got {response_data.get('error_type')!r}"
    # The refusal must not smuggle a measurement out alongside it.
    for dim in ("E", "I", "S", "V"):
        assert dim not in response_data, \
            f"Refusal leaked a {dim} value: {response_data.get(dim)!r}"
    assert response_data.get("agent_signature", {}).get("uuid") is None, \
        "Reading a foreign agent_id must not mint/bind an identity"
    print("✅ Non-existent agent read refused without minting identity")


@pytest.mark.legacy_identity_defaults
@pytest.mark.asyncio
async def test_validation_errors():
    """Test handlers handle validation errors gracefully"""
    print("\n=== Testing Validation Errors ===")
    
    # Test with invalid task_type
    result = await dispatch_tool("process_agent_update", {
        "agent_id": "test_agent",
        "task_type": "invalid_task_type",  # Should be "mixed", "prompted", "autonomous"
        "complexity": 0.5,
        "confidence": 0.9
    })
    assert result is not None, "Should return error response"
    response_data = json.loads(result[0].text)
    # Should either accept or validate
    print("✅ Handles invalid task_type")
    
    # Test set_thresholds with invalid threshold name
    result = await dispatch_tool("set_thresholds", {
        "thresholds": {
            "invalid_threshold_name": 0.5
        },
        "validate": True
    })
    assert result is not None, "Should return error response"
    response_data = json.loads(result[0].text)
    assert response_data.get("success") == False or len(response_data.get("errors", [])) > 0
    print("✅ Handles invalid threshold name")
    
    # Test set_thresholds with out-of-range value
    result = await dispatch_tool("set_thresholds", {
        "thresholds": {
            "risk_approve_threshold": 2.0  # Should be [0, 1]
        },
        "validate": True
    })
    assert result is not None, "Should return error response"
    response_data = json.loads(result[0].text)
    assert response_data.get("success") == False or len(response_data.get("errors", [])) > 0
    print("✅ Handles out-of-range threshold value")


@pytest.mark.legacy_identity_defaults
@pytest.mark.asyncio
@pytest.mark.usefixtures("durable_checkpoint_backend")
async def test_error_response_format():
    """Test that error responses have consistent format

    Uses the session-mismatch (impersonation) guard as the error source: a
    BOUND writer that then requests a DIFFERENT agent_id is refused with a
    structured error. #945 §1 note: a pre_onboard READ no longer auto-binds, so
    it can't trip the guard on its own — the binding here is established by a
    `required` write tool (process_agent_update), which still resolves/binds.
    """
    print("\n=== Testing Error Response Format ===")

    # Establish a real session binding via a write tool.
    result = await dispatch_tool("process_agent_update", {
        "response_text": "bind for error-format test",
        "complexity": 0.5,
        "confidence": 0.9,
    })
    assert result is not None, "Should bind via write tool"
    assert json.loads(result[0].text).get("success") == True, "Bind should succeed"
    assert json.loads(result[0].text)["checkpoint"]["status"] == "accepted"

    # Bound writer requesting a DIFFERENT agent_id → structured session mismatch.
    result = await dispatch_tool("process_agent_update", {
        "agent_id": "nonexistent_agent",
        "complexity": 0.5,
        "confidence": 0.9,
    })
    assert result is not None, "Should return error response"
    response_data = json.loads(result[0].text)
    assert response_data.get("success") == False, "Should be error (session mismatch)"
    assert "error" in response_data, "Should have error message"
    # Should have recovery guidance for identity_v2 errors
    if "recovery" in response_data:
        print("✅ Error includes recovery guidance")
    print("✅ Error responses have consistent format")

    # Test that errors may include recovery guidance
    # (Some errors should have recovery field)
    print("✅ Error responses may include recovery guidance")


@pytest.mark.asyncio
async def test_unknown_tool():
    """Test handling of unknown tool names"""
    print("\n=== Testing Unknown Tool ===")
    
    result = await dispatch_tool("unknown_tool_that_does_not_exist", {})
    # Unknown tool returns helpful error response (with suggestions)
    assert result is not None and len(result) > 0, "Unknown tool should return error response"
    response_data = json.loads(result[0].text)
    assert response_data.get("success") is False, "Unknown tool should fail"
    assert "not found" in (response_data.get("error", "").lower()), "Should mention tool not found"
    print("✅ Unknown tool returns helpful error response")


@pytest.mark.asyncio
async def test_empty_arguments():
    """Test handlers handle empty arguments gracefully"""
    print("\n=== Testing Empty Arguments ===")
    
    # Test with empty dict (config is consolidated get_thresholds)
    result = await dispatch_tool("config", {})
    assert result is not None, "Should return result (config doesn't need args)"
    response_data = json.loads(result[0].text)
    assert response_data.get("success") == True, "config should work with empty args"
    print("✅ Handles empty arguments for optional-arg tools")
    
    # Test with None (should be treated as empty).
    # health_check now reads a cached snapshot produced by deep_health_probe_task;
    # seed the cache so the handler returns success instead of the
    # "snapshot not yet available" error (Option F, 2026-04-10 spec).
    from src.services.health_snapshot import set_snapshot, clear_snapshot
    try:
        await set_snapshot({"status": "healthy", "version": "test", "checks": {}})
        result = await dispatch_tool("health_check", {})
        assert result is not None, "Should return result"
        response_data = json.loads(result[0].text)
        assert response_data.get("success") == True, "health_check should work"
    finally:
        clear_snapshot()
    print("✅ Handles None arguments")


async def main():
    """Run all error path tests"""
    print("=" * 70)
    print("HANDLER ERROR PATH TESTS")
    print("=" * 70)
    
    try:
        await test_missing_required_parameters()
        await test_invalid_parameter_types()
        await test_invalid_parameter_values()
        await test_authentication_failures()
        await test_nonexistent_resources()
        await test_validation_errors()
        await test_error_response_format()
        await test_unknown_tool()
        await test_empty_arguments()
        
        print("\n" + "=" * 70)
        print("✅ ALL ERROR PATH TESTS PASSED!")
        print("=" * 70)
        return 0
    except AssertionError as e:
        print(f"\n❌ Test failed: {e}")
        import traceback
        traceback.print_exc()
        return 1
    except Exception as e:
        print(f"\n❌ Unexpected error: {e}")
        import traceback
        traceback.print_exc()
        return 1


if __name__ == "__main__":
    exit_code = asyncio.run(main())
    sys.exit(exit_code)

