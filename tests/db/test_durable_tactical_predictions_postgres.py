"""Real-PostgreSQL integration tests for durable core.tactical_predictions (migration 087)."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from src import monitor_prediction as mp
from src.checkpoints import CheckpointProvenance
from src.db.mixins.checkpoint import CheckpointMixin
from src.db.mixins.identity import IdentityMixin
from src.db.mixins.tool_usage import ToolUsageMixin
from src.outcomes import _TRUSTED_INGESTION_KEY, record_outcome
from tests.test_db_utils import (
    TEST_DB_URL,
    can_connect_to_test_db,
    ensure_test_database_schema,
)

asyncpg = pytest.importorskip("asyncpg")
pytestmark = pytest.mark.skipif(
    not can_connect_to_test_db(),
    reason="governance_test database not available",
)


class _PostgresPredictionBackend(CheckpointMixin, IdentityMixin, ToolUsageMixin):
    @asynccontextmanager
    async def acquire(self):
        conn = await asyncpg.connect(TEST_DB_URL)
        try:
            yield conn
        finally:
            await conn.close()

    async def get_latest_eisv_by_agent_id(self, _agent_id):
        return None

    async def get_latest_confidence_before(self, *, agent_id: str):
        return None


@pytest.mark.asyncio
async def test_postgres_durable_tactical_predictions_fk_restart_and_retention_cleanup(
    monkeypatch: pytest.MonkeyPatch,
):
    await ensure_test_database_schema()
    backend = _PostgresPredictionBackend()
    agent_id = f"pg-tactical-{uuid.uuid4().hex[:12]}"
    other_agent = f"pg-other-{uuid.uuid4().hex[:12]}"
    pred_id = f"pred-{uuid.uuid4()}"
    stale_unconsumed_id = f"pred-stale-{uuid.uuid4()}"

    async with backend.acquire() as conn:
        await conn.execute(
            "INSERT INTO core.agents (id, api_key, status) VALUES ($1, 'h', 'active') ON CONFLICT DO NOTHING",
            agent_id,
        )
        identity_id = await conn.fetchval(
            "INSERT INTO core.identities (agent_id, api_key_hash, status) VALUES ($1, 'h', 'active') RETURNING identity_id",
            agent_id,
        )

    try:
        receipt = await backend.accept_checkpoint(
            agent_id=agent_id,
            identity_id=int(identity_id),
            idempotency_key="k1",
            request_payload=b'{"schema":"checkin.request.v1"}',
            report_excerpt="minted forecast",
            provenance=CheckpointProvenance(
                epistemic_class="agent_report",
                identity_tier="strong",
                proof_origin="session",
            ),
            attempt_id=str(uuid.uuid4()),
        )

        # 1) Insert linked to real core.checkpoints row + unlinked synthetic checkpoint_id:
        assert await backend.record_tactical_prediction(
            prediction_id=pred_id,
            agent_id=agent_id,
            confidence=0.81,
            decision_action="proceed",
            checkpoint_id=receipt.checkpoint_id,
            ttl_seconds=1800.0,
            prediction_role="advertised",
        ) is True

        assert await backend.record_tactical_prediction(
            prediction_id=stale_unconsumed_id,
            agent_id=agent_id,
            confidence=0.65,
            checkpoint_id=str(uuid.uuid4()),  # not in core.checkpoints -> NULL FK safely
            ttl_seconds=10.0,
            created_at_epoch=(datetime.now(timezone.utc) - timedelta(days=10)).timestamp(),
        ) is True

        # Ownership check against real PostgreSQL:
        assert await backend.lookup_tactical_prediction(
            agent_id=other_agent, prediction_id=pred_id
        ) is None
        looked_up = await backend.lookup_tactical_prediction(
            agent_id=agent_id, prediction_id=pred_id
        )
        assert looked_up is not None
        assert looked_up["checkpoint_id"] == receipt.checkpoint_id
        assert looked_up["expired"] is False

        # 2) Post-restart outcome resolution against real PostgreSQL:
        monkeypatch.setenv("UNITARES_CHECKIN_ASSESSOR", "none")
        mp._AGENT_PREDICTIONS.clear()
        mp._NEUTRAL_PREDICTIONS.clear()
        fake_mcp = SimpleNamespace(monitors={}, agent_metadata={})

        with (
            patch("src.db.get_db", return_value=backend),
            patch("src.outcomes._get_monitor_runtime", return_value=fake_mcp),
            patch("src.mcp_handlers.shared.get_mcp_server", return_value=fake_mcp),
        ):
            res = await record_outcome(
                {
                    "agent_id": agent_id,
                    "outcome_type": "test_passed",
                    "is_bad": False,
                    "prediction_id": pred_id,
                    "verification_source": "external_signal",
                    _TRUSTED_INGESTION_KEY: True,
                }
            )
        assert res["prediction_binding"] == "registry"
        assert res["calibration_excluded"] is False

        after = await backend.lookup_tactical_prediction(
            agent_id=agent_id, prediction_id=pred_id
        )
        assert after is not None and after["consumed"] is True
        assert after["consumed_outcome_id"] == res["outcome_id"]

        # 2b) Deleting a linked core.checkpoints row sets tactical_predictions.checkpoint_id
        #     to NULL via ON DELETE SET NULL without breaking the durable prediction row:
        receipt2 = await backend.accept_checkpoint(
            agent_id=agent_id,
            identity_id=int(identity_id),
            idempotency_key="k2",
            request_payload=b'{"schema":"checkin.request.v1"}',
            report_excerpt="second forecast for fk delete check",
            provenance=CheckpointProvenance(
                epistemic_class="agent_report",
                identity_tier="strong",
                proof_origin="session",
            ),
            attempt_id=str(uuid.uuid4()),
        )
        fk_delete_pred_id = f"pred-fkdel-{uuid.uuid4()}"
        assert await backend.record_tactical_prediction(
            prediction_id=fk_delete_pred_id,
            agent_id=agent_id,
            confidence=0.77,
            checkpoint_id=receipt2.checkpoint_id,
            ttl_seconds=1800.0,
        ) is True
        async with backend.acquire() as conn:
            await conn.execute(
                "DELETE FROM core.checkpoint_outbox WHERE identity_id = $1",
                identity_id,
            )
            await conn.execute(
                "UPDATE core.checkpoint_streams SET last_checkpoint_id = $1::uuid, last_seq = 1 WHERE identity_id = $2",
                receipt.checkpoint_id,
                identity_id,
            )
            await conn.execute(
                "DELETE FROM core.checkpoints WHERE checkpoint_id = $1::uuid",
                receipt2.checkpoint_id,
            )
        after_ckpt_del = await backend.lookup_tactical_prediction(
            agent_id=agent_id, prediction_id=fk_delete_pred_id
        )
        assert after_ckpt_del is not None
        assert after_ckpt_del["checkpoint_id"] is None
        assert after_ckpt_del["confidence"] == pytest.approx(0.77)
        async with backend.acquire() as conn:
            await conn.execute(
                "DELETE FROM core.tactical_predictions WHERE prediction_id = $1",
                fk_delete_pred_id,
            )

        # 3a) Periodic server sweep (`prune_expired_tactical_predictions`) deletes aged
        #     unconsumed rows (>7d) while preserving consumed rows linked to outcomes:
        pruned_count = await backend.prune_expired_tactical_predictions(retention_hours=168.0)
        assert pruned_count >= 1
        assert await backend.lookup_tactical_prediction(
            agent_id=agent_id, prediction_id=stale_unconsumed_id
        ) is None
        assert await backend.lookup_tactical_prediction(
            agent_id=agent_id, prediction_id=pred_id
        ) is not None

        # 3b) Manual operator retention (`audit.cleanup_outcome_prediction_bindings`,
        #     invoked by `audit.drop_old_outcome_partitions`) retires consumed rows
        #     once their `audit.outcome_prediction_bindings` ledger row ages out:
        async with backend.acquire() as conn:
            await conn.execute(
                "DELETE FROM audit.outcome_calibration_deliveries WHERE agent_id = $1",
                agent_id,
            )
            await conn.execute(
                "DELETE FROM audit.outcome_events WHERE agent_id = $1",
                agent_id,
            )
            await conn.execute(
                "UPDATE audit.outcome_prediction_bindings SET canonical_outcome_ts = now() - interval '400 days' WHERE agent_id = $1",
                agent_id,
            )
            await conn.execute(
                "UPDATE core.tactical_predictions SET created_at = now() - interval '401 days', expires_at = now() - interval '400 days' WHERE agent_id = $1",
                agent_id,
            )
            await conn.fetchval("SELECT audit.cleanup_outcome_prediction_bindings(365)")
            remaining = await conn.fetchval(
                "SELECT count(*) FROM core.tactical_predictions WHERE agent_id = $1",
                agent_id,
            )
            assert remaining == 0
    finally:
        async with backend.acquire() as conn:
            await conn.execute("DELETE FROM audit.outcome_calibration_deliveries WHERE agent_id = $1", agent_id)
            await conn.execute("DELETE FROM audit.outcome_prediction_bindings WHERE agent_id = $1", agent_id)
            await conn.execute("DELETE FROM audit.outcome_events WHERE agent_id = $1", agent_id)
            await conn.execute("DELETE FROM core.tactical_predictions WHERE agent_id = $1", agent_id)
            await conn.execute("DELETE FROM core.checkpoint_outbox WHERE identity_id = $1", identity_id)
            await conn.execute("UPDATE core.checkpoint_streams SET last_checkpoint_id = NULL, last_seq = 0 WHERE identity_id = $1", identity_id)
            await conn.execute("DELETE FROM core.checkpoints WHERE identity_id = $1", identity_id)
            await conn.execute("DELETE FROM core.checkpoint_streams WHERE identity_id = $1", identity_id)
            await conn.execute("DELETE FROM core.identities WHERE identity_id = $1", identity_id)
            await conn.execute("DELETE FROM core.agents WHERE id = $1", agent_id)
