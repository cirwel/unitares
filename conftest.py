"""Repo-wide test guards that must be in place before any test module imports.

Redis: tests/conftest.py isolates PostgreSQL, and this root guard disables
optional Redis by default (``REDIS_ENABLED=0``) while also pointing
``REDIS_URL`` at a local port nothing listens on so even tests that explicitly
opt in (``REDIS_ENABLED=1``) cannot touch a live host Redis instance unless
they use fakeredis or patch ``REDIS_URL`` themselves. This file sits at the
repo root so it covers both testpaths (``tests/`` and ``agents/``), ensuring
the default suite exercises the shipped Redis-disabled PostgreSQL-primary
posture. Set ``UNITARES_TEST_LIVE_REDIS=1`` to opt out deliberately.

Dotenv: cold focused runs can first import application modules inside a
fixture. Keep those imports from loading a checkout or account .env into the
test process and its children. Tests of dotenv loading explicitly remove the
opt-out and use a synthetic file; the environment leak guard stays enabled.
"""

import os

os.environ["PYTHON_DOTENV_DISABLED"] = "1"

UNREACHABLE_REDIS_URL = "redis://127.0.0.1:1/0"

if os.environ.get("UNITARES_TEST_LIVE_REDIS") != "1":
    os.environ["REDIS_URL"] = UNREACHABLE_REDIS_URL
    os.environ["REDIS_ENABLED"] = "0"
    os.environ.pop("REDIS_SENTINEL_HOSTS", None)


def pytest_configure(config):
    """Fail the test whose teardown leaves os.environ changed (see
    tests/env_leak_guard.py). Registered as a plugin object rather than as
    hooks in this file so it also sees session-scoped fixtures, whose hooks
    pytest routes past directory-scoped conftests."""
    from tests.env_leak_guard import EnvLeakGuard

    if not config.pluginmanager.has_plugin("unitares-env-leak-guard"):
        config.pluginmanager.register(EnvLeakGuard(), "unitares-env-leak-guard")
