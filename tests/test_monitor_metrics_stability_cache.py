"""The stability check in get_monitor_metrics is cached by its inputs.

approximate_stability_check depends only on the control parameters it is
given (it takes the default dynamics parameters and a fixed complexity), and it
costs about 0.2 s on the server's event loop. Cached per agent, the entries for
every agent in one agent listing expired together, so every five minutes one
listing recomputed them all: 50 agents froze the server for 16-22 s
(2026-12-21: /health/live stalled at the same second each slow listing began).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from governance_core.parameters import DEFAULT_THETA, Theta
from src import monitor_metrics


def _monitor(agent_id: str, theta: Theta) -> SimpleNamespace:
    state = SimpleNamespace(unitaires_theta=theta)
    return SimpleNamespace(agent_id=agent_id, state=state)


@pytest.fixture
def calls(monkeypatch):
    seen: list[tuple] = []

    def fake_check(*, theta, dt):
        seen.append((theta.C1, theta.eta1, theta.eta2, dt))
        return {"stable": True, "alpha_estimate": 0.1, "violations": 0, "notes": "n"}

    monkeypatch.setattr(monitor_metrics, "approximate_stability_check", fake_check)
    monitor_metrics._stability_cache.clear()
    yield seen
    monitor_metrics._stability_cache.clear()


def test_agents_with_the_same_parameters_share_one_check(calls):
    for i in range(50):
        monitor_metrics._stability_for(_monitor(f"agent-{i}", DEFAULT_THETA))
    assert len(calls) == 1


def test_different_parameters_are_checked_separately(calls):
    other = Theta(C1=DEFAULT_THETA.C1 + 0.1, eta1=DEFAULT_THETA.eta1)
    first = monitor_metrics._stability_for(_monitor("a", DEFAULT_THETA))
    second = monitor_metrics._stability_for(_monitor("b", other))
    assert len(calls) == 2
    assert first is not second


def test_a_check_older_than_the_ttl_is_recomputed(calls, monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(monitor_metrics._time, "monotonic", lambda: clock[0])
    monitor_metrics._stability_for(_monitor("a", DEFAULT_THETA))
    clock[0] += monitor_metrics._STABILITY_CACHE_TTL - 1
    monitor_metrics._stability_for(_monitor("b", DEFAULT_THETA))
    assert len(calls) == 1
    clock[0] += 2
    monitor_metrics._stability_for(_monitor("c", DEFAULT_THETA))
    assert len(calls) == 2


def test_the_cache_stays_bounded(calls):
    for i in range(monitor_metrics._STABILITY_CACHE_MAX + 20):
        theta = Theta(C1=0.5 + i * 1e-4, eta1=DEFAULT_THETA.eta1)
        monitor_metrics._stability_for(_monitor(f"agent-{i}", theta))
    assert len(monitor_metrics._stability_cache) <= monitor_metrics._STABILITY_CACHE_MAX


def test_the_cached_result_matches_a_fresh_check():
    """The key is the whole input: a cached result is the real check's answer."""
    from config.governance_config import config
    from governance_core import approximate_stability_check

    monitor_metrics._stability_cache.clear()
    try:
        cached = monitor_metrics._stability_for(_monitor("a", DEFAULT_THETA))
        again = monitor_metrics._stability_for(_monitor("b", DEFAULT_THETA))
        fresh = approximate_stability_check(theta=DEFAULT_THETA, dt=config.DT)
    finally:
        monitor_metrics._stability_cache.clear()
    assert again is cached
    assert {k: cached[k] for k in fresh} == fresh
