"""Provider-side cooldowns for the subscription-CLI host adapters."""

from datetime import datetime

import pytest

from src.mcp_handlers.support import host_availability as ha

CODEX_LIMIT = (
    "Codex app-server reported: You’ve hit your usage limit. Visit "
    "https://chatgpt.com/codex/settings/usage to purchase more credits or try "
    "again at Sep 29th, 2026 9:10 PM."
)


@pytest.fixture(autouse=True)
def _fresh_state():
    ha._reset_for_tests()
    yield
    ha._reset_for_tests()


def test_codex_usage_limit_is_quota_with_its_stated_reset_time():
    now = datetime(2026, 9, 26, 12, 0).timestamp()
    got = ha.classify(CODEX_LIMIT, now=now)
    assert got["reason"] == "quota"
    assert got["stated_reset"] == datetime(2026, 9, 29, 21, 10).timestamp()


def test_claude_epoch_and_clock_reset_formats():
    now = datetime(2026, 9, 26, 12, 0).timestamp()
    epoch = ha.classify("Claude AI usage limit reached|1790000000", now=now)
    assert epoch == {"reason": "quota", "stated_reset": 1790000000.0}
    clock = ha.classify("5-hour limit reached ∙ resets 3pm", now=now)
    assert clock["stated_reset"] == datetime(2026, 9, 26, 15, 0).timestamp()
    past = ha.classify("5-hour limit reached ∙ resets 9:30am", now=now)
    assert past["stated_reset"] == datetime(2026, 9, 27, 9, 30).timestamp()  # tomorrow


def test_auth_failures_and_unrecognised_errors():
    assert ha.classify("Not logged in · Please run /login")["reason"] == "auth"
    assert ha.classify("You are not logged into Antigravity.")["reason"] == "auth"
    # Unrecognised: never takes a host out of rotation.
    assert ha.classify("Host CLI returned a malformed terminal answer envelope") is None
    assert ha.classify("Antigravity CLI exited 1") is None
    assert ha.classify("") is None


def test_a_stated_reset_is_honoured_but_capped():
    now = 1_000_000.0
    soon = ha.record_unavailable("codex:host-adapter",
                                 {"reason": "quota", "stated_reset": now + 3600}, now=now)
    assert soon["retry_after_source"] == "provider"
    assert ha.cooldown("codex:host-adapter", now=now + 3599) is not None
    assert ha.cooldown("codex:host-adapter", now=now + 3601) is None
    far = ha.record_unavailable("codex:host-adapter",
                                {"reason": "quota", "stated_reset": now + 3 * 86400}, now=now)
    # Three days away is re-checked after the cap, so a lifted limit is noticed.
    assert ha.cooldown("codex:host-adapter", now=now + ha.STATED_RESET_CAP_S + 1) is None
    assert far["retry_after_source"] == "provider"


def test_without_a_stated_reset_the_backoff_doubles_and_caps():
    now = 1_000_000.0
    spans = []
    for _ in range(6):
        # Each failure lands after the previous cooldown lapsed (a re-probe).
        ha.record_unavailable("claude:host-adapter", {"reason": "auth", "stated_reset": None},
                              now=now)
        retry_after = ha._state["claude:host-adapter"]["retry_after"]
        spans.append(retry_after - now)
        now = retry_after + 1
    assert spans[:4] == [1800, 3600, 7200, 14400]
    assert spans[-1] == ha.BACKOFF_CAP_S


def test_concurrent_failures_in_one_window_back_off_once():
    """Review of #2486 (P3): three in-flight calls failing on one outage made
    a 2 h cooldown instead of 30 min."""
    now = 1_000_000.0
    for i in range(3):
        ha.record_unavailable("codex:host-adapter", {"reason": "auth", "stated_reset": None},
                              now=now + i)
    entry = ha._state["codex:host-adapter"]
    assert entry["failures"] == 1
    # One 30-minute window (nudged by the seconds between the failures), not 2 h.
    assert ha.BACKOFF_BASE_S <= entry["retry_after"] - now < 2 * ha.BACKOFF_BASE_S


def test_clear_ends_the_cooldown_and_the_backoff():
    ha.record_unavailable("antigravity:host-adapter", {"reason": "quota", "stated_reset": None})
    assert ha.cooldown("antigravity:host-adapter") is not None
    ha.clear("antigravity:host-adapter")
    assert ha.cooldown("antigravity:host-adapter") is None
    assert "antigravity:host-adapter" not in ha._state



def test_a_stated_reset_overrides_a_running_guess_even_when_sooner():
    """Review of #2486 (antigravity, round 3): a guessed backoff must not hide
    the provider's own, earlier reset time."""
    now = 1_000_000.0
    ha.record_unavailable("claude:host-adapter", {"reason": "auth", "stated_reset": None}, now=now)
    ha.record_unavailable("claude:host-adapter",
                          {"reason": "quota", "stated_reset": now + 300}, now=now + 1)
    entry = ha._state["claude:host-adapter"]
    assert entry["retry_after"] == now + 300 and entry["retry_after_source"] == "provider"
    # ...while a second guess inside the window still never shortens it.
    ha.record_unavailable("codex:host-adapter", {"reason": "auth", "stated_reset": None}, now=now)
    first = ha._state["codex:host-adapter"]["retry_after"]
    ha.record_unavailable("codex:host-adapter", {"reason": "auth", "stated_reset": None},
                          now=now - 10)
    assert ha._state["codex:host-adapter"]["retry_after"] == first



def test_a_guess_never_overwrites_a_stated_reset_in_its_window():
    """Review of #2486 (antigravity, round 4): an auth failure with no reset
    time, arriving while a stated reset runs, replaced it with a later guess."""
    now = 1_000_000.0
    ha.record_unavailable("codex:host-adapter",
                          {"reason": "quota", "stated_reset": now + 300}, now=now)
    ha.record_unavailable("codex:host-adapter",
                          {"reason": "auth", "stated_reset": None}, now=now + 1)
    entry = ha._state["codex:host-adapter"]
    assert entry["retry_after"] == now + 300 and entry["retry_after_source"] == "provider"
    # The kept window keeps its cause: the auth guess did not set it.
    assert entry["reason"] == "quota"


# --- Durable PostgreSQL store: a restart remembers a provider at its limit ---

import asyncio  # noqa: E402
from contextlib import asynccontextmanager  # noqa: E402
import json  # noqa: E402
import time  # noqa: E402

QUOTA = {"reason": "quota", "stated_reset": None}


class _FakeCooldownDB:
    """In-memory fake PostgreSQL backend implementing core.provider_cooldowns SQL."""

    def __init__(self):
        self.rows: dict[str, dict] = {}
        self.acquire_timeouts: list[float | None] = []
        self.query_timeouts: list[float | None] = []

    @asynccontextmanager
    async def acquire(self, *, timeout=None):
        self.acquire_timeouts.append(timeout)
        yield self

    def seed(self, host_id: str, row: dict, *, ttl: float = 3600.0) -> None:
        self.rows[host_id] = {
            "host_id": host_id,
            **row,
            "_ttl": ttl,
            "_expires_mono": time.monotonic() + ttl,
        }

    async def fetchrow(self, sql: str, host_id: str, *, timeout=None):
        assert "core.provider_cooldowns" in sql
        assert "expires_at > now()" in sql
        self.query_timeouts.append(timeout)
        row = self.rows.get(host_id)
        if row is None or row["_expires_mono"] <= time.monotonic():
            return None
        return dict(row)

    async def fetch(self, sql: str, *, timeout=None):
        assert "core.provider_cooldowns" in sql
        assert "expires_at > now()" in sql
        self.query_timeouts.append(timeout)
        now_m = time.monotonic()
        return [dict(r) for r in self.rows.values() if r["_expires_mono"] > now_m]

    async def execute(self, sql: str, *args, timeout=None):
        assert "core.provider_cooldowns" in sql
        self.query_timeouts.append(timeout)
        if sql.lstrip().upper().startswith("DELETE"):
            self.rows.pop(args[0], None)
            return "DELETE 1"
        host_id, reason, retry_after, source, failures, detail, recorded_at, ttl = args
        existing = self.rows.get(host_id)
        now_m = time.monotonic()
        live_existing = existing is not None and existing["_expires_mono"] > now_m
        if live_existing:
            cur_src = existing["retry_after_source"]
            allowed = (
                (source == "provider" and cur_src == "backoff")
                or (source == "provider" and cur_src == "provider" and recorded_at >= existing["recorded_at"])
                or (source == "backoff" and cur_src == "backoff" and retry_after >= existing["retry_after"])
            )
            if not allowed:
                return "INSERT 0 0"
        merged_failures = max(existing["failures"], failures) if live_existing else failures
        self.rows[host_id] = {
            "host_id": host_id,
            "reason": reason,
            "retry_after": retry_after,
            "retry_after_source": source,
            "failures": merged_failures,
            "detail": detail,
            "recorded_at": recorded_at,
            "_ttl": ttl,
            "_expires_mono": now_m + ttl,
        }
        return "INSERT 0 1"


@pytest.fixture
def pg_db(monkeypatch):
    """A fake PostgreSQL backend in place of the live one."""
    fake = _FakeCooldownDB()
    monkeypatch.setattr(ha, "_get_db", lambda: fake)
    return fake


def _restart():
    """What a gov restart does to this module: the process state is gone."""
    ha._reset_for_tests()


@pytest.mark.asyncio
async def test_a_cooldown_survives_a_restart(pg_db):
    now = 1_000_000.0
    view = await ha.record_unavailable_async(
        "codex:host-adapter", {"reason": "quota", "stated_reset": now + 3600},
        detail="usage limit", now=now)
    stored = pg_db.rows["codex:host-adapter"]
    assert 3590 <= stored["_ttl"] <= 3600  # expires_at TTL = retry_after - now
    assert all(t == ha.DB_TIMEOUT_S for t in pg_db.acquire_timeouts)
    assert all(t == ha.DB_TIMEOUT_S for t in pg_db.query_timeouts)

    _restart()
    assert ha.cooldown("codex:host-adapter", now=now + 60) is None  # cache empty
    assert await ha.load_from_store(now=now + 60) == 1
    restored = ha.cooldown("codex:host-adapter", now=now + 60)
    assert restored == view  # same window, source, reason and failure count
    assert ha.cooldown("codex:host-adapter", now=now + 3601) is None


@pytest.mark.asyncio
async def test_a_restored_window_follows_the_window_rules(pg_db):
    now = 1_000_000.0
    await ha.record_unavailable_async("claude:host-adapter", QUOTA, now=now)
    _restart()
    await ha.load_from_store(now=now + 1)
    # Inside the restored window a further guess changes nothing...
    await ha.record_unavailable_async("claude:host-adapter", QUOTA, now=now + 2)
    assert ha._state["claude:host-adapter"]["retry_after"] == now + ha.BACKOFF_BASE_S
    assert ha._state["claude:host-adapter"]["failures"] == 1
    # ...and a provider-stated reset still wins over the restored guess.
    await ha.record_unavailable_async(
        "claude:host-adapter", {"reason": "quota", "stated_reset": now + 120}, now=now + 3)
    _restart()
    await ha.load_from_store(now=now + 4)
    entry = ha._state["claude:host-adapter"]
    assert entry["retry_after"] == now + 120 and entry["retry_after_source"] == "provider"


@pytest.mark.asyncio
async def test_the_backoff_keeps_counting_across_a_restart(pg_db):
    """The failure count comes back with the window, so the first failure
    after a restored window lapses backs off one step longer, not from 30m."""
    now = 1_000_000.0
    await ha.record_unavailable_async("claude:host-adapter", QUOTA, now=now)
    _restart()
    await ha.load_from_store(now=now + 1)
    after = now + ha.BACKOFF_BASE_S + 1  # the restored window has lapsed
    view = await ha.record_unavailable_async("claude:host-adapter", QUOTA, now=after)
    assert view["consecutive_failures"] == 2
    assert ha._state["claude:host-adapter"]["retry_after"] == after + 2 * ha.BACKOFF_BASE_S


@pytest.mark.asyncio
async def test_a_write_syncs_a_window_it_did_not_know_about(pg_db):
    """Another process (or the run before a restart whose load lost the race
    with the first call) holds a stated reset: a local guess must not replace
    it in PostgreSQL."""
    now = 1_000_000.0
    await ha.record_unavailable_async(
        "codex:host-adapter", {"reason": "quota", "stated_reset": now + 7200}, now=now)
    _restart()  # no load: the cache has not seen it
    view = await ha.record_unavailable_async(
        "codex:host-adapter", {"reason": "auth", "stated_reset": None}, now=now + 5)
    assert view["retry_after_source"] == "provider"
    assert view["reason"] == "quota"
    assert pg_db.rows["codex:host-adapter"]["retry_after"] == now + 7200


@pytest.mark.asyncio
async def test_a_stored_window_is_still_capped_at_twelve_hours(pg_db):
    now = 1_000_000.0
    pg_db.seed("codex:host-adapter", {
        "reason": "quota", "retry_after": now + 7 * 86400, "retry_after_source": "provider",
        "failures": 1, "detail": "", "recorded_at": now})
    await ha.load_from_store(now=now)
    assert ha._state["codex:host-adapter"]["retry_after"] == now + ha.STATED_RESET_CAP_S


@pytest.mark.asyncio
async def test_lapsed_and_malformed_rows_are_ignored(pg_db):
    now = 1_000_000.0
    pg_db.seed("claude:host-adapter", {
        "reason": "quota", "retry_after": now - 1, "retry_after_source": "backoff",
        "failures": 1, "detail": "", "recorded_at": now - 10})
    pg_db.seed("codex:host-adapter", {
        "reason": "quota", "retry_after": "not-a-float", "retry_after_source": "backoff",
        "failures": 1, "detail": "", "recorded_at": now})
    pg_db.seed("antigravity:host-adapter", {
        "reason": "quota", "retry_after": now + 60, "retry_after_source": "made-up",
        "failures": 1, "detail": "", "recorded_at": now})
    assert await ha.load_from_store(now=now) == 0
    assert ha._state == {}


@pytest.mark.asyncio
async def test_clear_removes_the_row_so_a_restart_does_not_resurrect_it(pg_db):
    now = 1_000_000.0
    await ha.record_unavailable_async("claude:host-adapter", QUOTA, now=now)
    await ha.clear_async("claude:host-adapter")
    assert "claude:host-adapter" not in pg_db.rows
    _restart()
    assert await ha.load_from_store(now=now + 1) == 0


class _BrokenDB:
    @asynccontextmanager
    async def acquire(self, *, timeout=None):
        raise ConnectionError("postgres down")
        yield  # pragma: no cover


class _TimeoutDB:
    @asynccontextmanager
    async def acquire(self, *, timeout=None):
        yield self

    async def fetchrow(self, *a, **k):
        raise TimeoutError("statement timeout")

    fetch = execute = fetchrow


@pytest.mark.asyncio
@pytest.mark.parametrize("db", [None, _BrokenDB(), _TimeoutDB()],
                         ids=["absent", "raising", "timeout"])
async def test_db_down_means_in_process_behaviour(monkeypatch, db):
    monkeypatch.setattr(ha, "_get_db", lambda: db)
    now = 1_000_000.0
    view = await ha.record_unavailable_async(
        "codex:host-adapter", {"reason": "quota", "stated_reset": now + 600}, now=now)
    assert view["retry_after_source"] == "provider"
    assert ha.cooldown("codex:host-adapter", now=now + 1) is not None
    assert await ha.load_from_store(now=now + 1) == 0
    assert ha.cooldown("codex:host-adapter", now=now + 1) is not None  # load kept it
    await ha.clear_async("codex:host-adapter")
    assert ha.cooldown("codex:host-adapter", now=now + 1) is None


@pytest.mark.asyncio
async def test_a_failed_delete_on_recovery_is_logged(monkeypatch, caplog):
    monkeypatch.setattr(ha, "_get_db", lambda: _BrokenDB())
    await ha.clear_async("codex:host-adapter")
    assert "was not deleted" in caplog.text


def test_an_older_stated_reset_arriving_late_does_not_replace_a_newer_one():
    """Review round 3 (antigravity): the call that saw its failure first can
    finish second; the later statement must still win."""
    now = 1_000_000.0
    ha.record_unavailable("codex:host-adapter",
                          {"reason": "quota", "stated_reset": now + 600}, now=now + 10)
    ha.record_unavailable("codex:host-adapter",
                          {"reason": "quota", "stated_reset": now + 3600}, now=now + 5)
    entry = ha._state["codex:host-adapter"]
    assert entry["retry_after"] == now + 600 and entry["recorded_at"] == now + 10


@pytest.mark.asyncio
async def test_concurrent_stated_resets_keep_the_later_statement(monkeypatch):
    """The same race end to end: the first caller's DB read is slow."""
    fake = _FakeCooldownDB()
    slow_once = {"left": 1}

    class _SlowFirstRead:
        @asynccontextmanager
        async def acquire(self, *, timeout=None):
            yield self

        async def fetchrow(self, sql, host_id, *, timeout=None):
            if slow_once["left"]:
                slow_once["left"] -= 1
                await asyncio.sleep(0.05)
            return await fake.fetchrow(sql, host_id, timeout=timeout)

        async def execute(self, sql, *args, timeout=None):
            return await fake.execute(sql, *args, timeout=timeout)

    monkeypatch.setattr(ha, "_get_db", lambda: _SlowFirstRead())
    now = 1_000_000.0
    first = ha.record_unavailable_async(
        "codex:host-adapter", {"reason": "quota", "stated_reset": now + 3600}, now=now)
    second = ha.record_unavailable_async(
        "codex:host-adapter", {"reason": "quota", "stated_reset": now + 600}, now=now + 1)
    await asyncio.gather(first, second)
    assert ha._state["codex:host-adapter"]["retry_after"] == now + 600
    assert fake.rows["codex:host-adapter"]["retry_after"] == now + 600


class _SlowOpDB:
    """Fake PG backend whose named SQL operation is delayed once, to force
    network completion order the opposite way round from call order."""

    def __init__(self, fake: _FakeCooldownDB, slow: str):
        self._fake, self._slow, self._left = fake, slow, 1

    @asynccontextmanager
    async def acquire(self, *, timeout=None):
        yield self

    async def fetchrow(self, sql, host_id, *, timeout=None):
        return await self._fake.fetchrow(sql, host_id, timeout=timeout)

    async def execute(self, sql, *args, timeout=None):
        op = "delete" if sql.lstrip().upper().startswith("DELETE") else "upsert"
        if op == self._slow and self._left:
            self._left -= 1
            await asyncio.sleep(0.05)
        return await self._fake.execute(sql, *args, timeout=timeout)


async def _race(monkeypatch, slow: str, first, second):
    fake = _FakeCooldownDB()
    client = _SlowOpDB(fake, slow)
    monkeypatch.setattr(ha, "_get_db", lambda: client)
    task = asyncio.ensure_future(first())
    await asyncio.sleep(0.01)  # the first call is now inside its slow operation
    await second()
    await task
    return fake.rows.get("codex:host-adapter")


@pytest.mark.asyncio
async def test_a_slow_write_cannot_resurrect_a_window_a_newer_success_cleared(monkeypatch):
    """Codex review (P2): a failure's UPSERT that lands after a newer success's
    DELETE would reload a cleared window on the next restart."""
    stored = await _race(
        monkeypatch, "upsert",
        lambda: ha.record_unavailable_async("codex:host-adapter", QUOTA),
        lambda: ha.clear_async("codex:host-adapter"),
    )
    assert ha.cooldown("codex:host-adapter") is None
    assert stored is None  # PostgreSQL agrees with the process


@pytest.mark.asyncio
async def test_a_slow_delete_cannot_erase_a_newer_failure(monkeypatch):
    stored = await _race(
        monkeypatch, "delete",
        lambda: ha.clear_async("codex:host-adapter"),
        lambda: ha.record_unavailable_async("codex:host-adapter", QUOTA),
    )
    assert ha.cooldown("codex:host-adapter") is not None
    assert stored is not None  # the newer failure survives a restart


@pytest.mark.asyncio
async def test_overlapping_load_from_store_does_not_resurrect_cleared_cooldown(monkeypatch):
    """Council finding #3: if clear_async() lands while load_from_store() is
    awaiting PostgreSQL, load_from_store() must not resurrect the cleared row."""
    fake = _FakeCooldownDB()
    now = 1_000_000.0
    fake.seed("codex:host-adapter", {
        "reason": "quota", "retry_after": now + 3600, "retry_after_source": "provider",
        "failures": 2, "detail": "usage limit", "recorded_at": now,
    })

    read_started = asyncio.Event()
    release_read = asyncio.Event()

    class _GatedLoadDB:
        @asynccontextmanager
        async def acquire(self, *, timeout=None):
            yield self

        async def fetch(self, sql, *, timeout=None):
            rows = await fake.fetch(sql, timeout=timeout)
            read_started.set()
            await release_read.wait()
            return rows

        async def execute(self, sql, *args, timeout=None):
            return await fake.execute(sql, *args, timeout=timeout)

    monkeypatch.setattr(ha, "_get_db", lambda: _GatedLoadDB())

    load_task = asyncio.create_task(ha.load_from_store(now=now + 10))
    await read_started.wait()

    # Provider recovers while startup load is still in flight.
    await ha.clear_async("codex:host-adapter")
    assert "codex:host-adapter" not in fake.rows

    release_read.set()
    adopted = await load_task

    assert adopted == 0
    assert ha.cooldown("codex:host-adapter", now=now + 11) is None
    assert "codex:host-adapter" not in ha._state


@pytest.mark.asyncio
async def test_stale_sync_pg_writer_cannot_regress_newer_cooldown(pg_db):
    """Council finding #3: ON CONFLICT DO UPDATE guards against an older
    recorded_at overwriting a newer live cooldown written concurrently."""
    now = 1_000_000.0
    pg_db.seed("codex:host-adapter", {
        "reason": "quota", "retry_after": now + 600, "retry_after_source": "provider",
        "failures": 3, "detail": "newer", "recorded_at": now + 20,
    })
    # Stale local state with an older recorded_at attempts to sync to PG.
    ha._state["codex:host-adapter"] = {
        "reason": "auth", "retry_after": now + 1800, "retry_after_source": "backoff",
        "failures": 1, "detail": "stale", "recorded_at": now + 5,
    }
    await ha._sync_pg("codex:host-adapter", now + 21)

    stored = pg_db.rows["codex:host-adapter"]
    assert stored["recorded_at"] == now + 20
    assert stored["retry_after"] == now + 600
    assert stored["detail"] == "newer"
    assert stored["failures"] == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("db", [None, _BrokenDB(), _TimeoutDB()],
                         ids=["none", "raising", "timeout"])
async def test_recovery_db_failure_or_absence_is_logged_once_per_host(
        monkeypatch, caplog, db):
    """PostgreSQL is always configured in production; any missing/failed delete
    logs once per host until a delete lands."""
    monkeypatch.setattr(ha, "_get_db", lambda: db)
    monkeypatch.setattr(ha, "_redis_configured", lambda: False)
    await ha.clear_async("codex:host-adapter")
    assert "was not deleted" in caplog.text
    assert "core.provider_cooldowns" in caplog.text
    caplog.clear()
    await ha.clear_async("codex:host-adapter")  # same outage: logged once
    assert "was not deleted" not in caplog.text


@pytest.mark.asyncio
async def test_a_landed_delete_rearms_the_warning(monkeypatch, caplog, pg_db):
    monkeypatch.setattr(ha, "_redis_configured", lambda: False)
    monkeypatch.setattr(ha, "_get_db", lambda: None)
    await ha.clear_async("codex:host-adapter")
    monkeypatch.setattr(ha, "_get_db", lambda: pg_db)  # DB back: delete lands
    await ha.clear_async("codex:host-adapter")
    caplog.clear()
    monkeypatch.setattr(ha, "_get_db", lambda: None)  # a second outage
    await ha.clear_async("codex:host-adapter")
    assert "was not deleted" in caplog.text


@pytest.mark.asyncio
async def test_clear_async_runs_pg_and_legacy_redis_deletes_concurrently(
    monkeypatch, caplog
):
    """PG and legacy Redis deletes overlap via asyncio.gather (deterministic rendezvous)."""
    pg_entered = asyncio.Event()
    redis_entered = asyncio.Event()
    pg_rendezvous_ok = False
    redis_rendezvous_ok = False

    class _BarrierDeleteDB:
        @asynccontextmanager
        async def acquire(self, *, timeout=None):
            yield self

        async def execute(self, sql, *args, timeout=None):
            nonlocal pg_rendezvous_ok
            pg_entered.set()
            await asyncio.wait_for(redis_entered.wait(), timeout=1.0)
            pg_rendezvous_ok = True
            return "DELETE 1"

    class _BarrierDeleteRedis:
        async def delete(self, *keys):
            nonlocal redis_rendezvous_ok
            redis_entered.set()
            await asyncio.wait_for(pg_entered.wait(), timeout=1.0)
            redis_rendezvous_ok = True
            return 1

    async def _redis():
        return _BarrierDeleteRedis()

    monkeypatch.setattr(ha, "_get_db", lambda: _BarrierDeleteDB())
    monkeypatch.setattr(ha, "_redis_configured", lambda: True)
    monkeypatch.setattr(ha, "_get_redis", _redis)

    # Sequential execution times out on the first barrier and leaves its
    # rendezvous flag False (and logs "was not deleted"); concurrent execution
    # via asyncio.gather completes both barriers cleanly.
    with caplog.at_level("WARNING", logger=ha.__name__):
        await ha.clear_async("codex:host-adapter")
    assert pg_rendezvous_ok and redis_rendezvous_ok
    assert "was not deleted" not in caplog.text


@pytest.mark.asyncio
async def test_hf_clear_bounded_defers_and_coalesces_slow_clear(monkeypatch):
    """model_inference._clear_hf_cooldown_bounded returns after its inline budget
    without cancelling clear_async, coalesces redundant concurrent clears to one
    in-flight task, and keeps the shielded clear alive on caller cancellation."""
    from src.mcp_handlers.support import model_inference

    release = asyncio.Event()
    completed = asyncio.Event()
    started = asyncio.Event()
    calls = 0
    cancelled = False

    async def _slow_clear(host_id: str, **kwargs) -> None:
        nonlocal calls, cancelled
        calls += 1
        started.set()
        try:
            await release.wait()
            completed.set()
        except asyncio.CancelledError:
            cancelled = True
            raise

    monkeypatch.setattr(ha, "clear_async", _slow_clear)
    # First call times out past inline budget -> defers without cancelling.
    finished_1 = await model_inference._clear_hf_cooldown_bounded(budget_s=0.02)
    assert finished_1 is False
    assert calls == 1
    assert not cancelled

    # Second overlapping call coalesces onto the single in-flight clear task.
    finished_2 = await model_inference._clear_hf_cooldown_bounded(budget_s=0.02)
    assert finished_2 is False
    assert calls == 1

    # Third caller cancelled mid-wait -> re-raises CancelledError, clear stays alive.
    waiter = asyncio.create_task(model_inference._clear_hf_cooldown_bounded(budget_s=5.0))
    await asyncio.wait_for(started.wait(), timeout=1.0)
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert not cancelled
    assert not completed.is_set()

    release.set()
    await asyncio.wait_for(completed.wait(), timeout=1.0)
    assert not cancelled
    assert calls == 1
    # Wait a tick for the done callback to drain tracking state.
    await asyncio.sleep(0)
    assert not model_inference._deferred_cooldown_tasks
    assert asyncio.get_running_loop() not in model_inference._inflight_hf_clears


@pytest.mark.asyncio
async def test_hf_clear_after_intervening_failure_does_not_coalesce_with_stale_clear(
    monkeypatch, pg_db
):
    """A success arriving after a queued 429 must queue a fresh clear behind
    that failure rather than joining a clear that started before the 429."""
    from src.mcp_handlers.support import model_inference

    first_delete_entered = asyncio.Event()
    release_first_delete = asyncio.Event()
    delete_calls = 0

    class _SlowFirstDeleteDB:
        @asynccontextmanager
        async def acquire(self, *, timeout=None):
            yield self

        async def execute(self, sql, *args, timeout=None):
            nonlocal delete_calls
            if "DELETE FROM core.provider_cooldowns" in sql:
                delete_calls += 1
                if delete_calls == 1:
                    first_delete_entered.set()
                    await release_first_delete.wait()
            return await pg_db.execute(sql, *args, timeout=timeout)

        async def fetchrow(self, sql, *args, timeout=None):
            return await pg_db.fetchrow(sql, *args, timeout=timeout)

        async def fetch(self, sql, *args, timeout=None):
            return await pg_db.fetch(sql, *args, timeout=timeout)

    monkeypatch.setattr(ha, "_get_db", lambda: _SlowFirstDeleteDB())
    monkeypatch.setattr(ha, "_redis_configured", lambda: False)

    # 1. Clear T1 enters _write_lock and blocks inside slow PG delete.
    t1_done = await model_inference._clear_hf_cooldown_bounded(budget_s=0.02)
    assert t1_done is False
    await asyncio.wait_for(first_delete_entered.wait(), timeout=1.0)

    # 2. A 429 arrives and queues record_unavailable_async behind T1.
    record_task = asyncio.create_task(
        ha.record_unavailable_async(
            "hf:router", {"reason": "quota", "stated_reset": None}, detail="429"
        )
    )
    await asyncio.sleep(0)  # Let record_unavailable_async bump epoch & queue on lock

    # 3. A subsequent HF success arrives -> sees newer failure epoch and queues T2 behind 429.
    t2_done = await model_inference._clear_hf_cooldown_bounded(budget_s=0.02)
    assert t2_done is False

    # 4. Release T1's DB delete -> T1 -> 429 record -> T2 clear execute in FIFO order.
    release_first_delete.set()
    await asyncio.wait_for(record_task, timeout=1.0)
    # Wait for T2 to finish draining.
    pending = list(model_inference._deferred_cooldown_tasks)
    if pending:
        await asyncio.wait_for(asyncio.gather(*pending), timeout=1.0)
    await asyncio.sleep(0)

    assert delete_calls == 2
    assert ha.cooldown("hf:router") is None
    assert not pg_db.rows


@pytest.mark.asyncio
async def test_load_from_store_starting_mid_clear_delete_cannot_resurrect_cooldown(
    monkeypatch, pg_db
):
    """If load_from_store() starts AFTER clear_async() called clear() (bumping
    the generation once) but BEFORE PostgreSQL DELETE commits, the post-delete
    generation bump inside _write_lock prevents _adopt() from resurrecting the
    deleted cooldown."""
    now = 1_790_000_000.0
    await ha.record_unavailable_async(
        "hf:router", {"reason": "quota", "stated_reset": None}, detail="429", now=now,
    )
    assert "hf:router" in pg_db.rows

    delete_entered = asyncio.Event()
    release_delete = asyncio.Event()

    class _MidDeleteDB:
        @asynccontextmanager
        async def acquire(self, *, timeout=None):
            yield self

        async def execute(self, sql, *args, timeout=None):
            if "DELETE FROM core.provider_cooldowns" in sql:
                delete_entered.set()
                await release_delete.wait()
            return await pg_db.execute(sql, *args, timeout=timeout)

        async def fetch(self, sql, *args, timeout=None):
            return await pg_db.fetch(sql, *args, timeout=timeout)

    monkeypatch.setattr(ha, "_get_db", lambda: _MidDeleteDB())
    monkeypatch.setattr(ha, "_redis_configured", lambda: False)

    # 1. clear_async runs clear() (gen 1 -> 2) and blocks mid-DELETE under _write_lock.
    clear_task = asyncio.create_task(ha.clear_async("hf:router"))
    await asyncio.wait_for(delete_entered.wait(), timeout=1.0)

    # 2. load_from_store starts now: snapshots gen=2, reads the still-uncommitted PG row,
    #    then blocks waiting on _write_lock.
    load_task = asyncio.create_task(ha.load_from_store(now=now + 1))
    await asyncio.sleep(0)
    await asyncio.sleep(0)

    # 3. Release DELETE -> commits & bumps gen 2 -> 3 before releasing _write_lock.
    release_delete.set()
    await asyncio.wait_for(clear_task, timeout=1.0)
    adopted = await asyncio.wait_for(load_task, timeout=1.0)

    assert adopted == 0
    assert ha.cooldown("hf:router", now=now + 1) is None
    assert not pg_db.rows


@pytest.mark.asyncio
async def test_delayed_hf_clear_cannot_erase_newer_failure_recorded_before_task_starts(
    monkeypatch, pg_db
):
    """If an earlier success schedules clear_async via _clear_hf_cooldown_bounded
    (ensure_future) and an already-ready failure runs before that clear task
    starts and acquires _write_lock, clear_async sees the newer failure epoch
    and skips clearing so the newer cooldown survives."""
    from src.mcp_handlers.support import model_inference

    now = 1_790_000_000.0
    monkeypatch.setattr(ha, "_get_db", lambda: pg_db)
    monkeypatch.setattr(ha, "_redis_configured", lambda: False)

    # Queue t_clear ahead of t_fail on the ready queue:
    # 1. t_clear runs first, captures epoch=0, calls ensure_future(clear_async)
    #    which appends clear_task BEHIND t_fail on the ready queue, then yields.
    # 2. t_fail runs next (before clear_task starts!), bumps epoch 0 -> 1, and
    #    acquires _write_lock first to record the quota cooldown.
    # 3. clear_task runs last, acquires _write_lock, sees epoch 1 != 0, and skips.
    t_clear = asyncio.create_task(
        model_inference._clear_hf_cooldown_bounded(budget_s=1.0)
    )
    t_fail = asyncio.create_task(
        ha.record_unavailable_async(
            "hf:router", {"reason": "quota", "stated_reset": None}, detail="429", now=now,
        )
    )
    await asyncio.gather(t_clear, t_fail)

    assert ha.cooldown("hf:router", now=now + 1) is not None
    assert "hf:router" in pg_db.rows


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["unreachable", "raising"])
async def test_clear_async_warns_when_legacy_redis_delete_fails_even_if_pg_succeeds(
    monkeypatch, caplog, pg_db, mode
):
    """Codex #3: if PG delete succeeds but Redis is configured and fails or is
    unavailable, clear_async() must still emit the recovery warning."""
    import logging

    class _BrokenRedis:
        async def delete(self, *keys):
            raise ConnectionError("redis down")

    async def _redis():
        return None if mode == "unreachable" else _BrokenRedis()

    monkeypatch.setattr(ha, "_redis_configured", lambda: True)
    monkeypatch.setattr(ha, "_get_redis", _redis)

    with caplog.at_level(logging.WARNING, logger="src.mcp_handlers.support.host_availability"):
        await ha.clear_async("codex:host-adapter")
    assert "was not deleted" in caplog.text
    assert "legacy Redis" in caplog.text


@pytest.mark.asyncio
async def test_load_from_store_restores_pg_and_legacy_redis_when_redis_enabled(monkeypatch, pg_db):
    """Codex #3 / Claude #5: production startup (restore_host_cooldowns ->
    load_from_store) restores legacy Redis cooldowns when Redis is enabled."""
    from src import background_maintenance_tasks

    fakeredis = pytest.importorskip("fakeredis")
    import fakeredis.aioredis

    fake_redis = fakeredis.aioredis.FakeRedis(decode_responses=True)

    async def _redis():
        return fake_redis

    monkeypatch.setattr(ha, "_redis_configured", lambda: True)
    monkeypatch.setattr(ha, "_get_redis", _redis)
    now = 1_000_000.0
    pg_db.seed("codex:host-adapter", {
        "reason": "quota", "retry_after": now + 3600, "retry_after_source": "provider",
        "failures": 2, "detail": "pg row", "recorded_at": now})
    await fake_redis.set(
        ha.REDIS_KEY_PREFIX + "claude:host-adapter",
        json.dumps({
            "reason": "auth", "retry_after": now + 1800, "retry_after_source": "backoff",
            "failures": 1, "detail": "legacy redis", "recorded_at": now,
        }),
    )

    # load_from_store() (and restore_host_cooldowns()) adopts both PG and legacy Redis.
    adopted = await ha.load_from_store(now=now)
    assert adopted == 2
    assert ha.cooldown("codex:host-adapter", now=now + 1)["detail"] == "pg row"
    assert ha.cooldown("claude:host-adapter", now=now + 1)["detail"] == "legacy redis"

    # restore_host_cooldowns() delegates to load_from_store() and restores legacy Redis too.
    _restart()
    monkeypatch.setattr(ha.time, "time", lambda: now)
    await background_maintenance_tasks.restore_host_cooldowns()
    assert ha.cooldown("claude:host-adapter", now=now + 1)["detail"] == "legacy redis"

    # load_from_redis() remains a thin alias for load_from_store().
    _restart()
    assert await ha.load_from_redis(now=now) == 2


@pytest.mark.asyncio
async def test_load_from_store_and_clear_make_zero_redis_calls_when_redis_disabled(
    monkeypatch, pg_db
):
    """When Redis is disabled, load_from_store() and clear_async() never call _get_redis."""
    async def _boom():
        raise AssertionError("Redis must not be called when disabled")

    monkeypatch.setattr(ha, "_redis_configured", lambda: False)
    monkeypatch.setattr(ha, "_get_redis", _boom)

    now = 1_000_000.0
    pg_db.seed("codex:host-adapter", {
        "reason": "quota", "retry_after": now + 3600, "retry_after_source": "provider",
        "failures": 1, "detail": "pg only", "recorded_at": now})
    assert await ha.load_from_store(now=now) == 1
    await ha.clear_async("codex:host-adapter")
    assert "codex:host-adapter" not in pg_db.rows


@pytest.mark.asyncio
async def test_clear_async_removes_legacy_redis_key_when_redis_enabled(monkeypatch, pg_db):
    """Clearing a recovered host deletes any legacy Redis key too so restart cannot resurrect it."""
    fakeredis = pytest.importorskip("fakeredis")
    import fakeredis.aioredis

    fake_redis = fakeredis.aioredis.FakeRedis(decode_responses=True)

    async def _redis():
        return fake_redis

    monkeypatch.setattr(ha, "_redis_configured", lambda: True)
    monkeypatch.setattr(ha, "_get_redis", _redis)
    now = 1_000_000.0
    legacy_key = ha.REDIS_KEY_PREFIX + "claude:host-adapter"
    await fake_redis.set(
        legacy_key,
        json.dumps({
            "reason": "quota", "retry_after": now + 3600, "retry_after_source": "provider",
            "failures": 1, "detail": "legacy", "recorded_at": now,
        }),
    )
    assert await ha.load_from_store(now=now) == 1
    await ha.clear_async("claude:host-adapter")
    assert await fake_redis.get(legacy_key) is None

    _restart()
    assert await ha.load_from_store(now=now + 1) == 0


@pytest.mark.asyncio
async def test_slow_acquire_is_bounded_by_db_timeout_and_warns(monkeypatch, caplog):
    """Claude #4: slow _ensure_pool()/acquire() is bounded to DB_TIMEOUT_S and logs WARNING."""
    import logging

    class _SlowAcquireDB:
        @asynccontextmanager
        async def acquire(self, *, timeout=None):
            await asyncio.sleep(5.0)
            yield self

    monkeypatch.setattr(ha, "_get_db", lambda: _SlowAcquireDB())
    monkeypatch.setattr(ha, "DB_TIMEOUT_S", 0.05)

    started = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="src.mcp_handlers.support.host_availability"):
        view = await ha.record_unavailable_async(
            "codex:host-adapter", QUOTA, now=1_000_000.0
        )
    elapsed = time.monotonic() - started
    assert elapsed < 1.0
    assert view["reason"] == "quota"
    assert "timed out after 0.05s" in caplog.text


@pytest.mark.asyncio
async def test_connection_timeout_or_exhausted_logs_warning(monkeypatch, caplog):
    """PostgresBackend translates acquire timeout into ConnectionError; log at WARNING."""
    import logging

    class _PoolExhaustedDB:
        @asynccontextmanager
        async def acquire(self, *, timeout=None):
            raise ConnectionError("PostgreSQL connection pool exhausted.")
            yield  # pragma: no cover

    monkeypatch.setattr(ha, "_get_db", lambda: _PoolExhaustedDB())
    with caplog.at_level(logging.WARNING, logger="src.mcp_handlers.support.host_availability"):
        assert await ha.load_from_store(now=1_000_000.0) == 0
    assert "timed out/exhausted" in caplog.text


def test_redis_configured_reads_public_redis_client_switch(monkeypatch):
    import src.cache.redis_client as rc

    monkeypatch.setattr(rc, "is_redis_enabled", lambda: True)
    assert ha._redis_configured() is True
    monkeypatch.setattr(rc, "is_redis_enabled", lambda: False)
    assert ha._redis_configured() is False
