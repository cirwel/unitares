"""Pytest configuration for the unitares-sdk test suite.

The resident roster is deployment config (UNITARES_RESIDENTS), empty by
default. The SDK's KNOWN_RESIDENT_NAMES is resolved at module-import time
from this env var, so configure the canonical fleet here BEFORE any test
imports unitares_sdk._substrate.
"""
import os

os.environ.setdefault(
    "UNITARES_RESIDENTS",
    "Lumen,Vigil,Sentinel,Watcher,Steward,Chronicler",
)

import pytest


@pytest.fixture
def real_probe():
    """Request this fixture to run GovernanceClient._probe_transport for real."""
    return True


@pytest.fixture(autouse=True)
def _stub_transport_probe(request, monkeypatch):
    """Most client tests mock the MCP transport and have no server to probe.

    connect() opens one plain connection before the MCP handshake (see
    GovernanceClient._probe_transport); stub it out unless a test asks for
    ``real_probe``.
    """
    if "real_probe" in request.fixturenames:
        return
    from unitares_sdk.client import GovernanceClient

    async def _no_probe(self, timeout=None):
        return None

    monkeypatch.setattr(GovernanceClient, "_probe_transport", _no_probe)
