"""
Pytest configuration and fixtures for unitares tests.
"""
import os
import sys
import pytest
import pytest_asyncio
import tempfile
import warnings
import sys
import asyncio
from collections import defaultdict, deque
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

# Redirect Python Sentinel's log (#2942) to a temp path BEFORE any test imports
# the agent module. Even though Python Sentinel is retired,
# tests under agents/sentinel/tests/ call run_cycle() and log fixture findings
# to ~/Library/Logs/unitares-sentinel.log unless redirected before import.
os.environ.setdefault(
    "SENTINEL_LOG_FILE",
    str(Path(tempfile.gettempdir()) / "unitares-sentinel-test.log"),
)

# The resident roster is now deployment config (UNITARES_RESIDENTS), empty by
# default for user-agnostic installs. The test suite validates the resident
# machinery against historical reference-resident fixtures, so configure it
# BEFORE any test
# imports src.grounding.class_indicator (KNOWN_RESIDENT_LABELS is resolved at
# module-import time from this env var). Tests that need a different roster set
# the env var and call class_indicator.load_resident_labels() directly.
os.environ.setdefault(
    "UNITARES_RESIDENTS",
    "Lumen,Vigil,Sentinel,Watcher,Steward,Chronicler",
)

# The resident-progress registry is likewise deployment config, loaded from a
# JSON manifest (UNITARES_RESIDENT_PROGRESS_MANIFEST), empty by default. Point
# the suite at its isolated reference-resident fixture BEFORE any test imports
# src.resident_progress.registry (RESIDENT_PROGRESS_REGISTRY is built at
# module-import time). Tests that vary it call load_resident_progress_registry()
# directly or patch the registry.
os.environ.setdefault(
    "UNITARES_RESIDENT_PROGRESS_MANIFEST",
    str(Path(__file__).resolve().parent / "resident_progress" / "reference_manifest.json"),
)

# Agent-state lock backend. Production defaults to the PostgreSQL advisory lock
# (src/state_locking.py), but most tests exercise the lock with a mocked/absent
# DB and assert file-lock semantics — so the suite defaults to the fcntl backend.
# Tests covering the advisory path opt in explicitly via monkeypatch.setenv.
os.environ.setdefault("UNITARES_AGENT_LOCK_BACKEND", "fcntl")

# Filter ResourceWarnings globally before any imports
warnings.filterwarnings("ignore", category=ResourceWarning)


def pytest_configure(config):
    """Configure pytest to filter noisy ResourceWarnings from DB drivers."""
    warnings.filterwarnings(
        "ignore",
        message="unclosed database",
        category=ResourceWarning
    )


# Track AsyncMock coroutine leaks across the session. We cannot catch them
# via `filterwarnings = error:...` in pyproject.toml because pytest wraps
# every test in `warnings.catch_warnings(record=True)`, which captures
# warnings into a log instead of letting an "error" filter promote them to
# exceptions. The `pytest_warning_recorded` hook fires for each recorded
# warning — we inspect each one, stash the unawaited-coroutine ones, and
# fail the session at teardown.
#
# Why fail at session teardown instead of per-test:
#   - The warning often fires after the test body has returned but before
#     pytest's per-test catch_warnings context exits (GC between items).
#     Failing the already-completed test would require mutating its outcome,
#     which pytest doesn't expose cleanly.
#   - Session-level exit-status signal is enough to make CI fail, which is
#     the actual regression gate we want.
_ASYNCMOCK_LEAKS: list = []


def pytest_warning_recorded(warning_message, nodeid, when, location):
    """Capture unawaited-coroutine warnings for session-level enforcement."""
    msg = str(warning_message.message)
    if (
        "coroutine" in msg
        and "was never awaited" in msg
        and warning_message.category is RuntimeWarning
    ):
        _ASYNCMOCK_LEAKS.append((nodeid, when, msg.splitlines()[0]))


def pytest_sessionfinish(session, exitstatus):
    """Fail the session if any AsyncMock coroutine leaks were observed."""
    if not _ASYNCMOCK_LEAKS:
        return
    import sys
    uniq = sorted({(nid, summary) for nid, _when, summary in _ASYNCMOCK_LEAKS})
    print(
        f"\n\nFAILED: {len(uniq)} unawaited AsyncMock coroutine leak(s):",
        file=sys.stderr,
    )
    for nid, summary in uniq[:15]:
        print(f"  - {nid}\n      {summary}", file=sys.stderr)
    if len(uniq) > 15:
        print(f"  ... and {len(uniq) - 15} more", file=sys.stderr)
    print(
        "\nHint: add an explicit AsyncMock stub to tests/conftest.py "
        "_isolate_db_backend for the leaking db method, or fix the test\n"
        "to ensure all mocked coroutines are awaited.\n",
        file=sys.stderr,
    )
    if exitstatus == 0:
        session.exitstatus = 1


@pytest.fixture(autouse=True)
def _isolate_db_backend(monkeypatch):
    """
    Prevent tests from accidentally connecting to production PostgreSQL.

    Sets a mock DB backend as the get_db() singleton, so any code path that
    reaches get_db() without explicit mocking gets a safe no-op mock instead
    of a real database connection. This prevents ghost agents from being
    created in the production database during test runs.

    Tests that need real DB access (e.g. test_postgres_backend_integration.py)
    create their own backend instances directly, bypassing get_db().

    Tests that already mock at higher levels (agent_storage, get_db patches)
    are unaffected — their mocks intercept before reaching the singleton.
    """
    import src.db as db_module
    import src.agent_storage as storage_module

    mock_backend = AsyncMock()
    # Identity operations
    mock_backend.get_identity.return_value = None
    mock_backend.get_identity_by_id.return_value = None
    mock_backend.upsert_identity.return_value = 1
    mock_backend.upsert_agent.return_value = True
    mock_backend.update_agent_fields.return_value = True
    mock_backend.list_identities.return_value = []
    mock_backend.list_recently_active_identities.return_value = []
    mock_backend.update_identity_status.return_value = True
    mock_backend.update_identity_metadata.return_value = True
    mock_backend.verify_api_key.return_value = True
    mock_backend.get_agent_label.return_value = None
    mock_backend.find_agent_by_label.return_value = None
    # Session operations
    mock_backend.create_session.return_value = True
    mock_backend.get_session.return_value = None
    mock_backend.get_session_binding.return_value = None
    mock_backend.upsert_session_binding.return_value = "inserted"
    mock_backend.refresh_session_binding_ttl.return_value = False
    mock_backend.refresh_session_binding_fingerprint.return_value = False
    mock_backend.delete_session_binding.return_value = False
    mock_backend.set_onboard_pin_pg.return_value = None
    mock_backend.set_onboard_pins_pg.return_value = (False, set())
    mock_backend.lookup_onboard_pin_pg.return_value = None
    mock_backend.lookup_onboard_pin_record_pg.return_value = None
    mock_backend.set_identity_anchor_pg.return_value = None
    mock_backend.lookup_identity_anchor_pg.return_value = None
    mock_backend.update_session_activity.return_value = True
    mock_backend.end_session.return_value = True
    mock_backend.get_active_sessions_for_identity.return_value = []
    mock_backend.cleanup_expired_sessions.return_value = 0
    # State operations
    mock_backend.record_agent_state.return_value = 1
    mock_backend.get_latest_agent_state.return_value = None
    mock_backend.get_agent_state_history.return_value = []
    mock_backend.get_all_latest_agent_states.return_value = []
    mock_backend.get_latest_agent_list_summaries.return_value = []
    mock_backend.reconstruct_eisv_series.return_value = {
        "E": [], "I": [], "S": [], "V": [],
    }
    # R1 v3.3-D provisional helpers + v3.3-C calibration_state singleton
    mock_backend.mark_lineage_provisional.return_value = True
    mock_backend.confirm_lineage.return_value = True
    mock_backend.is_lineage_provisional.return_value = False
    # R2 lineage lifecycle helpers (PR 1 — migration 036 + storage helpers).
    # Per the R2 plan §"Test 10 (meta)" — explicit stubs avoid the
    # AsyncMock auto-child coroutine-leak pattern noted in R1 v3.2-E.
    mock_backend.declare_lineage.return_value = True
    mock_backend.demote_lineage.return_value = True
    mock_backend.archive_lineage.return_value = True
    mock_backend.increment_chain_obs_count.return_value = 0
    mock_backend.stamp_lineage_eval.return_value = None
    mock_backend.are_lineages_provisional.return_value = {}
    # R2 PR 3 council fixes — re-declaration reset and symmetric
    # rejection clear. Default False so unit tests that don't seed a
    # terminal-state row exercise the no-op branch (matches the live
    # helper contract for active rows).
    mock_backend.reset_lineage_for_redeclaration.return_value = False
    mock_backend.clear_lineage_declaration.return_value = False
    # R2 PR 2 — lineage FSM single-query read. Default to None so tests
    # that don't seed a provisional/confirmed row exercise the
    # `no_parent` skip path. Per the R2 plan §"Test 10 (meta)" this
    # explicit stub avoids the AsyncMock auto-child coroutine-leak
    # pattern noted in R1 v3.2-E.
    mock_backend.read_lineage_state.return_value = None
    # R2 PR 4 — lineage-eval sweeper candidate selector. Default to an
    # empty list so tests that don't seed candidates exercise the
    # zero-work cycle path. Explicit stub avoids the AsyncMock auto-child
    # coroutine-leak pattern.
    mock_backend.select_lineage_eval_candidates.return_value = []
    # R2 PR 3 — cross-role pre-check reads `metadata.tags[0]`. Default
    # to None so the charitable orphan branch fires by default in unit
    # tests that don't seed a class tag (per the helper's contract:
    # missing class on either side → accept). Explicit stub avoids the
    # AsyncMock auto-child coroutine-leak pattern.
    mock_backend.read_class_tag.return_value = None
    mock_backend.read_r1_calibration_state.return_value = {
        "calibration_status": "seeded",
        "seeded_since": None,
        "earned_at": None,
        "failed_at": None,
        "updated_at": None,
    }
    mock_backend.transition_r1_calibration_state.return_value = {
        "calibration_status": "seeded",
        "seeded_since": None,
        "earned_at": None,
        "failed_at": None,
        "updated_at": None,
    }
    mock_backend.record_r1_score_audit.return_value = True
    # R1 v3.3-A public KG emission target — `kg_add_discovery` is fired
    # at the end of every score_trajectory_continuity call to publish the
    # redacted public node. Returns None on the real path; AsyncMock
    # leak-prevention requires an explicit stub.
    mock_backend.kg_add_discovery.return_value = None
    mock_backend.kg_get_superseded_by = AsyncMock(return_value={})
    mock_backend.kg_get_corrected_by = AsyncMock(return_value={})
    mock_backend.kg_resolve_supersession = AsyncMock(return_value={})
    mock_backend.kg_resolve_corrections = AsyncMock(return_value={})
    # Audit/tool operations
    mock_backend.append_audit_event.return_value = True
    mock_backend.query_audit_events.return_value = []
    mock_backend.search_audit_events.return_value = []
    mock_backend.append_tool_usage.return_value = True
    mock_backend.query_tool_usage.return_value = []
    # Calibration
    mock_backend.get_calibration.return_value = {}
    mock_backend.update_calibration.return_value = True
    # Graph
    mock_backend.graph_query.return_value = []
    mock_backend.graph_available.return_value = False
    # Thread operations
    mock_backend.get_agent_thread_info = AsyncMock(return_value=None)
    mock_backend.get_thread_nodes = AsyncMock(return_value=[])
    # Identity batch lookup (used by list_agents full-mode trust_tier fallback
    # in src/mcp_handlers/lifecycle/query.py:394). Without an explicit stub,
    # the auto-generated AsyncMock child leaked unawaited _execute_mock_call
    # coroutines whenever handle_list_agents walked trust_tier=None agents —
    # observed as 2 surviving RuntimeWarnings after the _lm/_lo rebind fix
    # (KG bug 2026-04-10T06:27:12.501426 follow-up).
    mock_backend.get_identities_batch = AsyncMock(return_value={})
    mock_backend.get_provisional_lineage_set = AsyncMock(return_value=set())
    # Baseline preload (src/mcp_handlers/updates/phases.py:667). Must return
    # None so the AgentBaseline.from_dict(AsyncMock) path doesn't fire — that
    # path calls `data.get('last_updated')` which on an AsyncMock returns a
    # coroutine that is never awaited. Latent bug surfaced after
    # governance_core was folded into this repo in 2026-04-24; before the
    # fold, `from governance_core import ...` in phases.py could silently
    # ImportError in CI and the entire preload block was skipped, masking
    # this leak.
    mock_backend.load_agent_baseline = AsyncMock(return_value=None)
    # External-grounding calibration feedback (enrich_external_grounding →
    # get_agent_external_calibration). Must return None (nothing accrued) so
    # the enrichment stays silent; without an explicit stub the auto-generated
    # AsyncMock child returns an AsyncMock whose dict(stats)/keys() call would
    # leak an unawaited _execute_mock_call coroutine — same class as
    # get_identities_batch above.
    mock_backend.get_agent_external_calibration = AsyncMock(return_value=None)
    # Health
    mock_backend.init.return_value = None
    mock_backend.close.return_value = None
    mock_backend.health_check.return_value = {"status": "ok", "backend": "test_mock"}
    # acquire() — must be a regular (non-async) call returning an async context manager
    from unittest.mock import MagicMock
    mock_conn = AsyncMock()
    mock_conn.fetch.return_value = []
    mock_conn.fetchval.return_value = None
    mock_conn.fetchrow.return_value = None
    mock_conn.execute.return_value = "SELECT 0"
    # KG store budget (src/storage/kg_write_budget.py): with no Redis in the
    # suite, every knowledge store charges the PostgreSQL fallback, which opens
    # a transaction on the pooled connection and runs a guarded INSERT. An
    # explicit transaction() avoids the AsyncMock auto-child coroutine leak,
    # and the guarded INSERT returns a row so a store reads as admitted; every
    # other fetchval keeps returning None.
    mock_conn.transaction = MagicMock(return_value=AsyncMock(
        __aenter__=AsyncMock(return_value=None),
        __aexit__=AsyncMock(return_value=False),
    ))

    async def _fetchval(query="", *args, **kwargs):
        if "INSERT INTO audit.rate_limits" in str(query):
            return args[0] if args else "admitted"
        return None

    mock_conn.fetchval.side_effect = _fetchval
    mock_backend.acquire = MagicMock(return_value=AsyncMock(
        __aenter__=AsyncMock(return_value=mock_conn),
        __aexit__=AsyncMock(return_value=False),
    ))
    # transaction() — same as acquire() for tests (returns same mock conn)
    mock_backend.transaction = MagicMock(return_value=AsyncMock(
        __aenter__=AsyncMock(return_value=mock_conn),
        __aexit__=AsyncMock(return_value=False),
    ))

    # Set mock as the singleton — ALL get_db() calls return this
    monkeypatch.setattr(db_module, "_db_instance", mock_backend)
    # Clear the db-ready cache so _ensure_db_ready() doesn't skip init
    storage_module._db_ready_cache.clear()

    # Also neutralize src.dialectic_db, which keeps its OWN singleton
    # (DialecticDB instance) that would otherwise open a real asyncpg pool
    # during tests and leak AsyncMock coroutines when handlers call
    # pg_update_phase / resolve_session_async. Observed failures:
    #   - test_dialectic_session_handlers::TestSaveSession::test_save_session_error_logged_not_raised
    #   - test_lifecycle_recovery::TestDetectStuckAgentsAutoRecover::test_auto_recover_*_triggers_dialectic
    # Every dialectic_db.*_async wrapper does `db = await get_dialectic_db();
    # return await db.<method>(...)` — so we need a mock with those methods
    # as AsyncMock returning safe defaults.
    try:
        import src.dialectic_db as dialectic_db_module
        mock_dialectic_db = AsyncMock()
        mock_dialectic_db.update_session_phase.return_value = True
        mock_dialectic_db.update_session_reviewer.return_value = True
        mock_dialectic_db.update_session_status.return_value = True
        mock_dialectic_db.resolve_session.return_value = True
        async def _claim_resolution_effect(
            session_id,
            owner_token,
            *,
            paused_agent_id,
            reviewer_agent_id,
            effect_required,
            pause_token,
            resolution,
        ):
            if not effect_required:
                return {
                    "session_id": session_id,
                    "paused_agent_id": paused_agent_id,
                    "reviewer_agent_id": reviewer_agent_id,
                    "effect_required": False,
                    "pause_token": None,
                    "resolution_payload_json": resolution,
                    "state": "applied",
                    "owner_token": None,
                    "attempt_count": 0,
                    "claimed": False,
                    "execution_result_json": {
                        "success": True,
                        "no_op": True,
                        "reason": "active_at_session_open",
                    },
                }
            return {
                "session_id": session_id,
                "paused_agent_id": paused_agent_id,
                "reviewer_agent_id": reviewer_agent_id,
                "effect_required": True,
                "pause_token": pause_token,
                "resolution_payload_json": resolution,
                "state": "applying",
                "owner_token": owner_token,
                "attempt_count": 1,
                "claimed": True,
            }
        mock_dialectic_db.claim_resolution_effect.side_effect = (
            _claim_resolution_effect
        )
        mock_dialectic_db.complete_resolution_effect.return_value = True
        mock_dialectic_db.fail_resolution_effect.return_value = True
        mock_dialectic_db.acknowledge_resolution_effect.return_value = True
        mock_dialectic_db.quarantine_resolution_effect.return_value = True
        mock_dialectic_db.get_resolution_effect.return_value = None
        mock_dialectic_db.create_session.return_value = {"session_id": "mock-session"}
        mock_dialectic_db.get_session.return_value = None
        mock_dialectic_db.get_session_by_agent.return_value = None
        mock_dialectic_db.get_all_sessions_by_agent.return_value = []
        mock_dialectic_db.is_agent_in_active_session.return_value = False
        mock_dialectic_db.has_recently_reviewed.return_value = False
        mock_dialectic_db.add_message.return_value = 1
        mock_dialectic_db.get_active_sessions.return_value = []
        mock_dialectic_db.get_sessions_awaiting_reviewer.return_value = []
        mock_dialectic_db.init.return_value = None
        mock_dialectic_db.close.return_value = None
        # _ensure_pool / _pool: make _ensure_pool raise so the fast-path in
        # load_session_as_dict (src/mcp_handlers/dialectic/session.py:242)
        # hits its try/except and returns None cleanly, BEFORE it touches
        # compatible_acquire(db._pool) with a mock pool whose .fetchrow is a
        # plain MagicMock — that chain produced unawaited AsyncMock coroutines.
        mock_dialectic_db._ensure_pool = AsyncMock(
            side_effect=RuntimeError("test: dialectic DB pool not available")
        )
        mock_dialectic_db._pool = None
        monkeypatch.setattr(dialectic_db_module, "_db_instance", mock_dialectic_db)
    except ImportError:
        pass  # dialectic_db not available in some minimal test configs

    yield mock_backend

    # monkeypatch auto-restores _db_instance on teardown
    storage_module._db_ready_cache.clear()


@pytest.fixture
def first_party_tool_surface():
    """Assert governance tool contracts against THIS repo's tools only.

    The decorator registry describes the process, not the repo. An
    externally-installed ``governance_mcp.plugins`` package registers into the
    same ``_TOOL_DEFINITIONS`` dict, and on a developer machine that has one
    installed it can get there without anybody asking: until 2026-09-13
    ``tests/test_pi_orchestration.py`` imported ``unitares_pi_plugin.handlers``
    at module scope, so pytest COLLECTION fired that package's ``@mcp_tool``
    decorators before the first test ran, and several other tests called the
    plugin's ``register()`` to exercise its router. ``TOOL_HANDLERS``, meanwhile, snapshots the registry
    when ``src.mcp_handlers`` is imported. The tool surface a drift test then
    observes depends on which of those happened first — so
    ``test_every_advertised_tool_resolves_at_dispatch`` and
    ``test_orientation_compact_view_matches_the_wire`` failed on
    ``pi_restart_service`` / ``pi`` in a full local run while passing in every
    narrow slice, and CI (no plugin installed) never saw it.

    Lifting foreign registrations out for the duration keeps the assertions
    exact rather than weakening them to a subset comparison: what the test
    asserts is the surface this repo ships, which is the surface its
    TOOL_ORDER, mode sets and orientation code are written against. Whether a
    plugin's own tools are coherent is the plugin's suite to answer.

    Restores with ``setdefault`` so a tool the test itself registers under a
    lifted name wins.
    """
    # Settle the mounted registry too: full discovery no longer masks plugin
    # registrations retained there from collection or earlier plugin tests.
    from src import mcp_server
    from src.mcp_handlers.tool_stability import AGENT_WORKFLOW_ALIASES
    from src.mcp_handlers import TOOL_HANDLERS
    from src.mcp_handlers.decorators import (
        _TOOL_DEFINITIONS,
        list_plugin_registered_tools,
    )

    foreign = list_plugin_registered_tools()
    lifted_definitions = {
        name: _TOOL_DEFINITIONS.pop(name)
        for name in foreign
        if name in _TOOL_DEFINITIONS
    }
    lifted_handlers = {
        name: TOOL_HANDLERS.pop(name) for name in foreign if name in TOOL_HANDLERS
    }
    mounted = mcp_server.mcp._tool_manager._tools
    first_party = set(_TOOL_DEFINITIONS) | set(AGENT_WORKFLOW_ALIASES)
    lifted_mounted = {
        name: mounted.pop(name) for name in list(mounted) if name not in first_party
    }
    try:
        yield
    finally:
        for name, tool in lifted_mounted.items():
            mounted.setdefault(name, tool)
        for name, definition in lifted_definitions.items():
            _TOOL_DEFINITIONS.setdefault(name, definition)
        for name, handler in lifted_handlers.items():
            TOOL_HANDLERS.setdefault(name, handler)


@pytest.fixture(scope="session", autouse=True)
def _isolate_tool_usage_tracker(tmp_path_factory):
    """
    Redirect the tool_usage_tracker singleton to a session-scoped tmp file.

    governance_monitor.process_update() calls get_tool_usage_tracker().get_usage_stats()
    every cycle as part of dual-log complexity grounding. The default singleton
    points at <repo>/data/tool_usage.jsonl, which on developer machines accumulates
    to hundreds of MB / millions of entries — get_usage_stats() reads and json.loads()
    every line on each call.

    Measured cost (2026-05-06 dev box, 176MB / 1.09M-line tool_usage.jsonl):
      - Default tracker: 2779 ms / process_update
      - Tmp tracker:        0.3 ms / process_update  (~9000x speedup)

    Tests that legitimately exercise the tracker construct ToolUsageTracker
    directly with their own log_file (test_tool_usage_tracker.py), or patch
    get_tool_usage_tracker via unittest.mock.patch — both override this default.

    Session scope is safe because the tracker has no cross-test state we read;
    the file is only ever appended to and we never assert on its contents here.
    """
    import src.tool_usage_tracker as tut
    tmp_log = tmp_path_factory.mktemp("tool_usage") / "tool_usage.jsonl"
    original = tut._tool_usage_tracker
    tut._tool_usage_tracker = tut.ToolUsageTracker(log_file=tmp_log)
    try:
        yield tut._tool_usage_tracker
    finally:
        tut._tool_usage_tracker = original


@pytest.fixture(scope="session", autouse=True)
def _isolate_repo_data_writers(tmp_path_factory):
    """
    Keep the suite's audit log, heartbeats, state locks and calibration
    state out of <checkout>/data/.

    These writers derive their default path from the checkout. Without this,
    every run appends test agents (test_agent, div_bound, test_stress, ...)
    to data/audit_log.jsonl, which in a long-lived dev checkout grew to
    795MB / 1.4M lines, and nothing rotates it outside the live server.

    Three moves per writer: redirect the module default (covers instances
    built later, including fresh AuditLogger() calls in handlers), repoint
    the import-time singletons in place (covers the references other
    modules already bound), and export the env override (covers servers
    the suite spawns as subprocesses). Lazy calibration singletons are reset so
    they rebuild from the tmp default. Tests that pass their own path or
    patch the singleton still override this.
    """
    import sys

    root = tmp_path_factory.mktemp("repo_data")
    audit_file = root / "audit_log.jsonl"
    pid_dir = root / "processes"
    lock_dir = root / "locks"
    pid_dir.mkdir()
    lock_dir.mkdir()

    mp = pytest.MonkeyPatch()

    # Subprocess-spawned servers (test_unitares_cli_script.py) import fresh
    # and never see the patches below; the env vars reach them instead.
    cal_file = root / "calibration_state.json"
    seq_file = root / "sequential_calibration_state.json"
    mp.setenv("UNITARES_AUDIT_LOG", str(audit_file))
    mp.setenv("UNITARES_PROCESS_DIR", str(pid_dir))
    mp.setenv("UNITARES_LOCK_DIR", str(lock_dir))
    mp.setenv("UNITARES_CALIBRATION_STATE", str(cal_file))
    mp.setenv("UNITARES_SEQUENTIAL_CALIBRATION_STATE", str(seq_file))

    import src.audit_log as audit_log
    mp.setattr(audit_log, "DEFAULT_LOG_FILE", audit_file)
    mp.setattr(audit_log.audit_logger, "log_file", audit_file)

    import src.process_cleanup as process_cleanup
    mp.setattr(process_cleanup, "DEFAULT_PID_DIR", pid_dir)

    import src.state_locking as state_locking
    mp.setattr(state_locking, "DEFAULT_LOCK_DIR", lock_dir)

    apm = sys.modules.get("src.agent_process_mgmt")
    if apm is not None:
        mgr = apm.process_mgr
        mp.setattr(mgr, "pid_dir", pid_dir)
        mp.setattr(mgr, "heartbeat_file", pid_dir / mgr.heartbeat_file.name)
        mp.setattr(apm.lock_manager, "lock_dir", lock_dir)

    import src.calibration as calibration
    mp.setattr(calibration, "DEFAULT_STATE_FILE", cal_file)
    mp.setattr(calibration, "_calibration_checker_instance", None)

    import src.sequential_calibration as sequential_calibration
    mp.setattr(sequential_calibration, "DEFAULT_STATE_FILE", seq_file)
    mp.setattr(sequential_calibration, "_sequential_calibration_tracker_instance", None)

    # Isolate agent state files (data/agents/{agent_id}_state.json) per worker
    # so concurrent pytest workers never race on or delete each other's files.
    env_state_root = os.environ.get("UNITARES_TEST_AGENT_STATE_ROOT")
    agent_state_root = Path(env_state_root) if env_state_root else (root / "agent_state")
    global _ISOLATED_AGENT_STATE_ROOT
    prev_state_root = _ISOLATED_AGENT_STATE_ROOT
    _ISOLATED_AGENT_STATE_ROOT = agent_state_root

    from tests.helpers.agent_state_isolation import install_agent_state_isolation

    install_agent_state_isolation(
        agent_state_root,
        repo_root=Path(__file__).resolve().parent.parent,
        setattr_fn=mp.setattr,
    )

    try:
        yield root
    finally:
        _ISOLATED_AGENT_STATE_ROOT = prev_state_root
        mp.undo()


@pytest.fixture(autouse=True)
def _isolate_dialectic_emit_failure_ledger(monkeypatch, tmp_path):
    """Keep the Wave 3 instrument's emit-failure ledger out of data/dialectic.

    Fail-soft tests make audit emits fail on purpose, and each failure appends
    a durable ledger line (src/dialectic_session_writes.py).
    """
    monkeypatch.setenv(
        "UNITARES_DIALECTIC_EMIT_FAILURE_LEDGER",
        str(tmp_path / "instrument_emit_failures.jsonl"),
    )


@pytest.fixture(autouse=True)
def _isolate_recall_telemetry(monkeypatch, tmp_path):
    """Keep recall-miss telemetry out of the real data/telemetry file."""
    try:
        import src.recall_telemetry as recall_telemetry

        monkeypatch.setattr(
            recall_telemetry,
            "_telemetry_file",
            lambda: tmp_path / "recall_misses.jsonl",
        )
    except Exception:
        pass


@pytest.fixture(autouse=True)
def _neutralize_metadata_loading(monkeypatch):
    """
    Prevent ensure_metadata_loaded() from trying to connect to PostgreSQL.

    The canonical state lives on ``src.agent_metadata_model`` (the
    ``_model`` reference inside ``agent_metadata_persistence``). Patching
    ``agent_state._metadata_loaded`` alone is a no-op because that name is
    only an import-time copy of the bool — assigning to it does not
    propagate back to ``agent_metadata_model``. Pre-2026-05-06 the fixture
    only patched ``agent_state``, so every code path that hit
    ``require_registered_agent`` (e.g. all dialectic submit handlers) blocked
    for the full 5.0s ``_metadata_loaded_event.wait(timeout=5.0)`` ceiling
    inside ``ensure_metadata_loaded()``. Three suite tests sat at exactly
    5.01s for that reason.

    Patch the canonical module *and* pre-set the threading event so any
    handler that reaches ``ensure_metadata_loaded`` returns on the fast
    path. Tests that need to exercise the loader explicitly clear these
    in-place (see ``_isolate_identity_state`` teardown).
    """
    try:
        import src.agent_metadata_model as amm
        monkeypatch.setattr(amm, '_metadata_loaded', True, raising=False)
        monkeypatch.setattr(amm, '_metadata_loading', False, raising=False)
        amm._metadata_loaded_event.set()

        # Keep the legacy patch on agent_state for any code that introspects
        # via that re-exported name (defensive — not currently the hot path).
        try:
            import src.agent_state as agent_state
            monkeypatch.setattr(agent_state, '_metadata_loaded', True, raising=False)
        except Exception:
            pass
    except Exception as exc:
        import warnings
        warnings.warn(f"test cleanup failed: {exc}", stacklevel=2)


@pytest.fixture(autouse=True)
def _safe_background_task_spawns(monkeypatch):
    """
    Close fire-and-forget coroutines spawned from sync tests with no event loop.

    Some plugin registration paths opportunistically call background task
    helpers during plain synchronous tests. When that happens there is no
    running event loop, asyncio.create_task() raises RuntimeError, and the
    freshly-created coroutine would otherwise leak a "was never awaited"
    warning before the caller swallows the exception. In async tests or code
    paths with a live loop, preserve the real task creation behavior.
    """
    import src.background_tasks as background_tasks

    original_supervised_create_task = background_tasks._supervised_create_task

    def _safe_create_task(coro, *, name=None):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            if hasattr(coro, "close"):
                coro.close()
            return MagicMock(name=f"closed_task_{name or 'background'}")
        return original_supervised_create_task(coro, name=name)

    monkeypatch.setattr(background_tasks, "_supervised_create_task", _safe_create_task)
    monkeypatch.setattr(background_tasks, "create_tracked_task", _safe_create_task)


@pytest.fixture
def no_live_embeddings(monkeypatch):
    """Keep text-only KG tests independent of installed embedding models.

    Writes can schedule a background vector refresh and searches can encode a
    query even for rows without vectors. Loading a model can contact the model
    hub and leave OpenMP variables in the test process.
    """
    monkeypatch.setenv("UNITARES_EMBEDDING_RUNTIME", "none")


@pytest.fixture(autouse=True)
def _isolate_knowledge_graph_singleton():
    """
    Drop the cached knowledge-graph singleton between tests.

    src/knowledge_graph.py caches the backend in a module global
    (_graph_instance). A test that patches src.db.get_db and then, directly or
    through a handler, causes get_knowledge_graph() to build the backend leaves
    that mock DB inside the singleton -- the patch unwinds, the cached graph
    does not, and every later test in the process gets a graph whose db is a
    MagicMock.

    Observed: `pytest tests/test_update_workflow_service.py tests/smoke_test.py`
    failed test_knowledge_layer with "object MagicMock can't be used in 'await'
    expression" (src/storage/knowledge_graph_postgres.py:305). Neither file is
    at fault on its own; both pass alone. CI only stayed green because the two
    never landed in the same shard, so a routine change to the shard boundaries
    could surface it -- which makes it a latent trap rather than a known quirk.

    _graph_lock goes with it: it is created lazily precisely so it binds to the
    running event loop, and a lock retained from a finished test's loop is the
    same class of leak.

    Reset via sys.modules rather than an import, so this does not drag the
    knowledge-graph module into tests that never touch it.
    """
    yield
    module = sys.modules.get("src.knowledge_graph")
    if module is not None:
        module._graph_instance = None
        module._graph_lock = None
        module._age_deprecation_warned = False


@pytest.fixture(autouse=True)
def _isolate_sentence_transformers(monkeypatch):
    """Prevent accidental live SentenceTransformer loads and OpenMP env leaks.

    On machines where ``sentence-transformers`` is installed globally,
    background ``kg_embedding_refresh`` tasks spawned by ``KnowledgeGraphPostgres``
    would otherwise hit HuggingFace over the network and import PyTorch/OpenMP
    (setting ``KMP_DUPLICATE_LIB_OK`` / ``KMP_INIT_AT_FORK`` in ``os.environ``).
    Tests exercising the SentenceTransformer path explicitly patch
    ``SENTENCE_TRANSFORMERS_AVAILABLE = True`` with a fake module.
    """
    import src.embeddings as emb_module

    monkeypatch.setattr(emb_module, "SENTENCE_TRANSFORMERS_AVAILABLE", False)
    yield
    emb_module._embeddings_service = None
    emb_module._service_lock = None


@pytest.fixture(autouse=True)
def _identity_posture(request, monkeypatch):
    """Apply the permissive identity posture to tests marked for it.

    Strict identity is the server default: STRICT_IDENTITY_REQUIRED unset means
    on, and UNITARES_IDENTITY_STRICT unset means strict. Tests whose subject is
    the opt-out posture (auto-mint on a session miss, bare UUID resume that
    only logs) carry ``@pytest.mark.legacy_identity_defaults`` and get those
    values set explicitly; every other test runs under the shipped default.
    """
    if request.node.get_closest_marker("legacy_identity_defaults") is not None:
        monkeypatch.setenv("STRICT_IDENTITY_REQUIRED", "false")
        monkeypatch.setenv("UNITARES_IDENTITY_STRICT", "log")


@pytest.fixture(autouse=True)
def _stable_session_policy(monkeypatch):
    """Accept legacy agent-{uuid12} session ids across the suite.

    The product default refuses them when the server has a continuity key
    (identity/stable_session.py). Many fixtures bind legacy-shaped keys while
    also setting a continuity secret; tests of the policy itself set
    UNITARES_LEGACY_SESSION_IDS explicitly. Verified keyed ids are cached per
    process, so the cache is cleared between tests.
    """
    monkeypatch.setenv("UNITARES_LEGACY_SESSION_IDS", "accept")
    from src.mcp_handlers.identity.stable_session import forget_verified

    forget_verified()
    yield
    forget_verified()


@pytest.fixture(autouse=True)
def _continuity_secret_file(tmp_path, monkeypatch):
    """Point the generated continuity secret at a file that does not exist.

    Without a configured UNITARES_CONTINUITY_TOKEN_SECRET the server signs with
    a key it generated in data/secrets/ (src/continuity_secret.py). A test must
    not read or create that key in the checkout, and a test that sets no secret
    expects continuity tokens to be off.
    """
    monkeypatch.setenv(
        "UNITARES_CONTINUITY_TOKEN_SECRET_FILE",
        str(tmp_path / "continuity-secret-unset" / "continuity_token_secret"),
    )
    # A test that ran server startup must not leave its key held for the next.
    from src import continuity_secret

    monkeypatch.setattr(continuity_secret, "_held", None)


@pytest.fixture(autouse=True)
def _isolate_identity_state():
    """
    Reset all in-memory identity and session state between tests.

    Without this, each test that triggers dispatch or identity resolution
    accumulates ghost agent entries in shared module-level dicts. These
    persist across the entire test session because Python module globals
    survive between test functions.

    Clears:
    - _session_identities: session -> agent binding cache
    - _uuid_prefix_index: UUID prefix -> full UUID lookup
    - agent_metadata / monitors: server-level agent registries
    - pattern tracker per-agent state
    - middleware _tool_call_history: rate-limit loop detection
    - contextvars: session_context, mcp_session_id, transport_client_hint,
      session_signals, trajectory_confidence
    """
    yield

    # --- identity_shared module-level caches ---
    try:
        from src.mcp_handlers.identity.shared import (
            _session_identities, _uuid_prefix_index,
        )
        _session_identities.clear()
        _uuid_prefix_index.clear()
    except Exception as exc:
        import warnings
        warnings.warn(f"test cleanup failed: {exc}", stacklevel=2)

    # --- session_cache in-memory fallback & observed PG row coordinates ---
    try:
        if 'src.cache.session_cache' in sys.modules:
            sc_mod = sys.modules['src.cache.session_cache']
            if hasattr(sc_mod, '_fallback_cache'):
                sc_mod._fallback_cache.clear()
            if hasattr(sc_mod, '_observed_pg_rows'):
                sc_mod._observed_pg_rows.clear()
            if hasattr(sc_mod, '_fallback_op_counter'):
                sc_mod._fallback_op_counter = 0
    except Exception as exc:
        import warnings
        warnings.warn(f"test cleanup failed: {exc}", stacklevel=2)

    # --- agent_state (canonical) + mcp_server_std (re-exports) agent_metadata & monitors ---
    try:
        if 'src.agent_state' in sys.modules:
            mod = sys.modules['src.agent_state']
            if hasattr(mod, 'agent_metadata'):
                mod.agent_metadata.clear()
            if hasattr(mod, 'monitors'):
                mod.monitors.clear()
            # Reset metadata loading state so ensure_metadata_loaded doesn't carry over
            mod._metadata_loaded = False
            mod._metadata_loading = False
            mod._metadata_loaded_event.clear()
    except Exception as exc:
        import warnings
        warnings.warn(f"test cleanup failed: {exc}", stacklevel=2)
    try:
        if 'src.mcp_server_std' in sys.modules:
            mcp = sys.modules['src.mcp_server_std']
            if hasattr(mcp, 'agent_metadata'):
                mcp.agent_metadata.clear()
            if hasattr(mcp, 'monitors'):
                mcp.monitors.clear()
    except Exception as exc:
        import warnings
        warnings.warn(f"test cleanup failed: {exc}", stacklevel=2)

    # --- pattern tracker per-agent state ---
    try:
        from src.pattern_tracker import get_pattern_tracker
        tracker = get_pattern_tracker()
        if hasattr(tracker, 'pattern_history'):
            tracker.pattern_history.clear()
        if hasattr(tracker, 'investigations'):
            tracker.investigations.clear()
        if hasattr(tracker, 'hypotheses'):
            tracker.hypotheses.clear()
    except Exception as exc:
        import warnings
        warnings.warn(f"test cleanup failed: {exc}", stacklevel=2)

    # --- dialectic session in-memory state ---
    try:
        from src.mcp_handlers.dialectic.session import (
            ACTIVE_SESSIONS, _SESSION_METADATA_CACHE,
        )
        ACTIVE_SESSIONS.clear()
        _SESSION_METADATA_CACHE.clear()
    except Exception as exc:
        import warnings
        warnings.warn(f"test cleanup failed: {exc}", stacklevel=2)

    # --- middleware rate-limit loop history ---
    try:
        from src.mcp_handlers import middleware
        middleware._tool_call_history.clear()
    except Exception as exc:
        import warnings
        warnings.warn(f"test cleanup failed: {exc}", stacklevel=2)

    # --- contextvars (reset to defaults) ---
    try:
        from src.mcp_handlers.context import (
            _session_context,
            _mcp_session_id,
            _transport_client_hint,
            _session_signals,
            _trajectory_confidence,
            _session_resolution_source,
        )
        # Reset each contextvar to its default by setting then immediately
        # using the ContextVar default mechanism
        _session_context.set({})
        _mcp_session_id.set(None)
        _transport_client_hint.set(None)
        _session_signals.set(None)
        _trajectory_confidence.set(None)
        _session_resolution_source.set(None)
    except Exception as exc:
        import warnings
        warnings.warn(f"test cleanup failed: {exc}", stacklevel=2)


@pytest.fixture(autouse=True)
def _isolate_drift_telemetry(tmp_path, monkeypatch):
    """
    Redirect drift telemetry to a temp dir so tests don't pollute
    data/telemetry/drift_telemetry.jsonl (was generating ~17MB/day).
    """
    import src.drift_telemetry as dt_module
    old = dt_module._telemetry
    dt_module._telemetry = dt_module.DriftTelemetry(data_dir=tmp_path)
    yield
    dt_module._telemetry = old


_ISOLATED_AGENT_STATE_ROOT: Path | None = None


def _agent_state_root() -> Path:
    if _ISOLATED_AGENT_STATE_ROOT is not None:
        return _ISOLATED_AGENT_STATE_ROOT
    env_state_root = os.environ.get("UNITARES_TEST_AGENT_STATE_ROOT")
    if env_state_root:
        return Path(env_state_root)
    return Path(__file__).parent.parent


@pytest.fixture(autouse=True, scope="session")
def _cleanup_stale_ghost_files(_isolate_repo_data_writers):
    """Remove test agent files left over in this worker's isolated agents dir."""
    agents_dir = _agent_state_root() / "data" / "agents"
    if agents_dir.exists():
        for pattern in ["test_*_state.json", ".test_*_state.lock",
                        "mcp_*test*_state.json", ".mcp_*test*_state.lock"]:
            for f in agents_dir.glob(pattern):
                try:
                    f.unlink()
                except Exception:
                    pass
    yield


@pytest.fixture(autouse=True)
def _cleanup_ghost_agent_state_files(_isolate_repo_data_writers):
    """
    Remove agent state files created during each test.

    Tests that call dispatch_tool("process_agent_update") or create
    UNITARESMonitor instances with load_state=True auto-save state to
    data/agents/{agent_id}_state.json inside this worker's isolated state root.
    Without per-test cleanup, these accumulate and can cause cross-test
    contamination.
    """
    agents_dir = _agent_state_root() / "data" / "agents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    pre_existing = set(agents_dir.iterdir())

    yield

    # Remove files created during this test
    for f in agents_dir.iterdir():
        if f not in pre_existing:
            try:
                f.unlink()
            except Exception:
                pass


@pytest.fixture
def temp_db(tmp_path):
    """Provide a temporary database path for tests."""
    db_path = tmp_path / "test.db"
    yield db_path
    # Cleanup
    if db_path.exists():
        db_path.unlink()


def _code_touches_live_postgres(
    code,
    *,
    doc: str | None = None,
    module=None,
    _seen: set[int] | None = None,
) -> bool:
    """Inspect a function code object ( closures + same-module helpers) for test-DB markers."""
    import types as _types

    if _seen is None:
        _seen = set()
    if id(code) in _seen:
        return False
    _seen.add(id(code))

    if any(
        sym in code.co_names
        for sym in ("TEST_DB_URL", "ensure_test_database_schema", "truncate_test_tables")
    ):
        return True

    for const in code.co_consts:
        if isinstance(const, str):
            if doc is not None and const == doc:
                continue
            if "governance_test" in const and (
                "://" in const or const.startswith("governance_test")
            ):
                return True
        elif isinstance(const, _types.CodeType):
            if _code_touches_live_postgres(const, module=module, _seen=_seen):
                return True

    if module is not None:
        mod_name = getattr(module, "__name__", None)
        for sym in code.co_names:
            helper = getattr(module, sym, None)
            helper_code = getattr(helper, "__code__", None)
            if (
                helper_code is not None
                and getattr(helper, "__module__", None) == mod_name
                and _code_touches_live_postgres(
                    helper_code,
                    doc=getattr(helper, "__doc__", None),
                    module=module,
                    _seen=_seen,
                )
            ):
                return True

    return False


def _request_touches_live_postgres(request) -> bool:
    """Return True when a test item touches the shared live PostgreSQL test DB."""
    fixturenames = getattr(request, "fixturenames", ())
    if "live_postgres_backend" in fixturenames or "preservation_db" in fixturenames:
        return True

    nodeid = (getattr(request.node, "nodeid", "") or "").replace("\\", "/")
    if "tests/db/" in nodeid or "tests/resident_progress/" in nodeid:
        return True

    fspath = str(getattr(request.node, "path", None) or getattr(request, "fspath", "") or "").replace("\\", "/")
    if "/tests/db/" in fspath or "/tests/resident_progress/" in fspath:
        return True

    module = getattr(request, "module", None)
    if module is not None:
        if hasattr(module, "TEST_DB_URL") or hasattr(module, "ensure_test_database_schema"):
            return True
        for attr_name, attr_val in vars(module).items():
            if (
                attr_name != "__doc__"
                and isinstance(attr_val, str)
                and "governance_test" in attr_val
                and "://" in attr_val
            ):
                return True

    fn = getattr(request.node, "obj", None)
    code = getattr(fn, "__code__", None)
    if code is not None and _code_touches_live_postgres(
        code, doc=getattr(fn, "__doc__", None), module=module
    ):
        return True

    return False


@pytest.fixture(autouse=True)
def _serialize_live_postgres_tests(request):
    """Hold a cross-process flock across setup -> test -> teardown for live-DB tests.

    Prevents a concurrent pytest run in another worktree/process from issuing
    ``TRUNCATE ... CASCADE`` on ``governance_test`` mid-test. Pure unit tests do
    not touch ``governance_test`` and skip the lock completely.
    """
    if not _request_touches_live_postgres(request):
        yield
        return

    from tests.test_db_utils import test_db_lock

    with test_db_lock():
        yield


@pytest_asyncio.fixture
async def live_postgres_backend(monkeypatch):
    """
    Provide a real PostgresBackend connected to governance_test.

    Use for integration tests that need live DB. Skips if governance_test
    is unavailable. Schema is bootstrapped and tables truncated per test.
    See tests.test_db_utils for primitives.
    """
    from tests.test_db_utils import (
        TEST_DB_URL,
        can_connect_to_test_db,
        ensure_test_database_schema,
        truncate_test_tables,
        CALIBRATION_RESET_SQL,
    )

    if not can_connect_to_test_db():
        pytest.skip("governance_test database not available")

    await ensure_test_database_schema()

    # monkeypatch, not os.environ: these outlived the test before, and a
    # later session-scoped server fixture copied the pool bounds into its
    # subprocess (tests/env_leak_guard.py).
    monkeypatch.setenv("DB_POSTGRES_URL", TEST_DB_URL)
    monkeypatch.setenv("DB_POSTGRES_MIN_CONN", "1")
    monkeypatch.setenv("DB_POSTGRES_MAX_CONN", "3")
    monkeypatch.setenv("DB_AGE_GRAPH", "governance_graph")

    from src.db.postgres_backend import PostgresBackend

    be = PostgresBackend()
    await be.init()

    async with be.acquire() as conn:
        await truncate_test_tables(conn)
        await conn.execute(CALIBRATION_RESET_SQL)

    yield be
    bg_mod = sys.modules.get("src.background_tasks")
    if bg_mod is not None:
        loop = asyncio.get_running_loop()
        pending = [
            t
            for t in list(getattr(bg_mod, "_supervised_tasks", ()))
            if not t.done() and t.get_loop() is loop
        ]
        if pending:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*pending, return_exceptions=True),
                    timeout=2.0,
                )
            except asyncio.TimeoutError:
                for t in pending:
                    if not t.done():
                        t.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
    await be.close()


@pytest.fixture
def set_governance_config(monkeypatch):
    """Patch a GovernanceConfig attribute on the LIVE class (reload-safe).

    Resolves the class from sys.modules at call time, matching what
    ``from config.governance_config import GovernanceConfig`` inside a handler sees.
    Prefer this over a top-level import + ``monkeypatch.setattr(GovernanceConfig, …)``,
    which patches a stale class object once any other test has reloaded the module
    (reloaders: test_phases_pause_ttl, test_mcp_bearer_gate, test_behavioral_trajectory,
    test_grounding_scale_constants, test_process_management). Note: code that reads the
    module-level ``config`` *singleton* (``from config.governance_config import config``)
    should patch ``cfg.config`` directly — this helper targets the class.

        def test_x(set_governance_config):
            set_governance_config("VERIFICATION_FLOOR_ENABLED", True)
    """
    def _set(attr, value):
        import config.governance_config as cfg
        monkeypatch.setattr(cfg.GovernanceConfig, attr, value)
    return _set


@pytest.fixture(autouse=True)
def _reset_host_availability_cooldowns(monkeypatch):
    """Provider cooldowns are process-global; one test's recorded usage limit
    must not make a host unavailable in the next. Both its PostgreSQL and
    legacy Redis copies are cut off too, so a cooldown a test records is never
    written anywhere; the root conftest already mocks get_db() and points
    REDIS_URL at an unreachable port as backstops.

    Also resets in-process enrichment dedup fallback caches when loaded.

    Only a module already loaded is touched: importing it here would break
    files that stub ``src.mcp_handlers`` in ``sys.modules`` at import time
    (``test_age_sql_fallback.py`` run alone). One imported mid-test is still
    reset at teardown."""

    def _loaded():
        return sys.modules.get("src.mcp_handlers.support.host_availability")

    def _enrichment_helpers():
        return sys.modules.get("src.mcp_handlers.updates.enrichment_helpers")

    module = _loaded()
    if module is not None:
        async def _no_redis():
            return None

        monkeypatch.setattr(module, "_get_redis", _no_redis)
        if hasattr(module, "_get_db"):
            monkeypatch.setattr(module, "_get_db", lambda: None)
        module._reset_for_tests()
    eh = _enrichment_helpers()
    if eh is not None and hasattr(eh, "_reset_enrichment_dedup_caches_for_tests"):
        eh._reset_enrichment_dedup_caches_for_tests()
    yield
    module = _loaded()
    if module is not None:
        module._reset_for_tests()
    eh = _enrichment_helpers()
    if eh is not None and hasattr(eh, "_reset_enrichment_dedup_caches_for_tests"):
        eh._reset_enrichment_dedup_caches_for_tests()


@pytest.fixture
def resolved_diagnostic_reader():
    """An identity resolved by middleware, for direct handler tests."""
    from src.mcp_handlers.context import (
        reset_session_context, set_session_context, update_context_agent_id,
    )

    token = set_session_context()
    try:
        update_context_agent_id("diagnostic-reader")
        yield
    finally:
        reset_session_context(token)
