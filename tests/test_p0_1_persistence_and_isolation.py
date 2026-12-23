"""Pruebas P0-1: guardrail de pool, atomicidad, outbox, fencing tokens y aislamiento tenant."""

from contextlib import contextmanager
from pathlib import Path
from typing import Any

import psycopg
import pytest

from enterprise_v1_store import PostgresEnterpriseStore
from phase6_postgres_stores import (
    PostgresReconciliationStore,
    PostgresReportStore,
    PostgresWebhookStore,
)
from postgres_payment_store import PostgresPaymentStore
from storage_contract import StorageConflictError, StorageIntegrityError
from tenant_auth_store import PostgresAuditStore, PostgresTenantAuthStore

DSN = "postgresql://rielx_dev_app@127.0.0.1:5432/rielx_development"


class _FakeCursor:
    def __init__(self, handler):
        self._handler = handler
        self._last = None
        self.executed: list[tuple[str, tuple[Any, ...]]] = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql: str, params=()):
        self.executed.append((sql, tuple(params)))
        self._last = self._handler(sql, tuple(params))

    def fetchone(self):
        return self._last

    def fetchall(self):
        return self._last if isinstance(self._last, list) else []


class _FakeConn:
    def __init__(self, cursor: _FakeCursor):
        self._cursor = cursor
        self.committed = False
        self.rolled_back = False

    def cursor(self):
        return self._cursor

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True


class _FakePool:
    def __init__(self, handler):
        self.cursor = _FakeCursor(handler)
        self.conn = _FakeConn(self.cursor)

    @contextmanager
    def connection(self):
        yield self.conn


def test_pool_required_in_sandbox_and_production():
    store_classes = [
        PostgresEnterpriseStore,
        PostgresPaymentStore,
        PostgresWebhookStore,
        PostgresReconciliationStore,
        PostgresReportStore,
        PostgresTenantAuthStore,
        PostgresAuditStore,
    ]
    for cls in store_classes:
        for env in ("sandbox", "production"):
            with pytest.raises(RuntimeError, match="ConnectionPool obligatorio"):
                cls(DSN, env=env)
        # En development se permite dsn sin pool
        assert cls(DSN, env="development") is not None


def test_mark_payment_verified_atomic_and_outbox_mismatch():
    payload = {"event": "payment.verified", "tx_hash": "tx1", "delivered_amount": "10.00"}

    # Caso 1: flujo feliz PENDING -> VERIFIED
    def ok_handler(sql: str, params):
        if "FROM payment_requests" in sql and "FOR UPDATE" in sql:
            return {
                "id": "pr_1",
                "status": "PENDING",
                "network": "XRPL",
                "asset_id": "xrpl:XRP:native",
                "amount": "10.00",
            }
        if "INSERT INTO outbox_events" in sql:
            return {"event_id": "evt_real", "payload": payload}
        return None

    pool_ok = _FakePool(ok_handler)
    store_ok = PostgresEnterpriseStore(pool=pool_ok, env="production")
    res = store_ok.mark_payment_verified(
        tenant_id="tenant_a",
        end_to_end_id="E2E-1",
        tx_hash="tx1",
        delivered_amount="10.00",
        evidence={"validated": True},
        outbox_payload=payload,
        subscribed_endpoint_ids=["ep_1"],
    )
    assert res["outcome"] == "VERIFIED"
    assert res["event_id"] == "evt_real"
    assert pool_ok.conn.committed is True
    sqls = "\n".join(s for s, _ in pool_ok.cursor.executed)
    assert "INSERT INTO payment_verifications" in sqls
    assert "INSERT INTO outbox_events" in sqls
    assert "INSERT INTO webhook_deliveries" in sqls
    assert "INSERT INTO audit_events" in sqls

    # Caso 2: idempotente si ya está VERIFIED con el mismo tx_hash
    def idem_handler(sql: str, params):
        if "FROM payment_requests" in sql:
            return {"id": "pr_1", "status": "VERIFIED", "network": "XRPL", "asset_id": "xrpl:XRP:native", "amount": "10.00"}
        if "FROM payment_verifications" in sql:
            return {"tx_hash": "tx1"}
        return None

    res_idem = PostgresEnterpriseStore(pool=_FakePool(idem_handler), env="sandbox").mark_payment_verified(
        tenant_id="tenant_a",
        end_to_end_id="E2E-1",
        tx_hash="tx1",
        delivered_amount="10.00",
        evidence={},
        outbox_payload=payload,
    )
    assert res_idem["outcome"] == "IDEMPOTENT_OK"

    # Caso 3: conflicto si ya está VERIFIED con otro tx_hash
    with pytest.raises(StorageConflictError, match="ALREADY_VERIFIED_WITH_OTHER_TX"):
        PostgresEnterpriseStore(pool=_FakePool(idem_handler), env="sandbox").mark_payment_verified(
            tenant_id="tenant_a",
            end_to_end_id="E2E-1",
            tx_hash="tx_other",
            delivered_amount="10.00",
            evidence={},
            outbox_payload=payload,
        )

    # Caso 4: UniqueViolation en uq_verified_tx_per_network
    def dup_tx_handler(sql: str, params):
        if "FROM payment_requests" in sql:
            return {"id": "pr_2", "status": "PENDING", "network": "XRPL", "asset_id": "xrpl:XRP:native", "amount": "10.00"}
        if "INSERT INTO payment_verifications" in sql:
            raise psycopg.errors.UniqueViolation("uq_verified_tx_per_network")
        return None

    pool_dup = _FakePool(dup_tx_handler)
    with pytest.raises(StorageConflictError, match="TX_HASH_ALREADY_USED"):
        PostgresEnterpriseStore(pool=pool_dup, env="production").mark_payment_verified(
            tenant_id="tenant_a",
            end_to_end_id="E2E-2",
            tx_hash="tx1",
            delivered_amount="10.00",
            evidence={},
            outbox_payload=payload,
        )
    assert pool_dup.conn.rolled_back is True

    # Caso 5: OUTBOX_PAYLOAD_MISMATCH al recuperar conflicto de outbox_events
    def outbox_mismatch_handler(sql: str, params):
        if "FROM payment_requests" in sql:
            return {"id": "pr_3", "status": "PENDING", "network": "XRPL", "asset_id": "xrpl:XRP:native", "amount": "10.00"}
        if "INSERT INTO outbox_events" in sql:
            return None  # simula conflicto ON CONFLICT DO NOTHING
        if "SELECT event_id, payload" in sql:
            return {"event_id": "evt_existing", "payload": {"event": "payment.verified", "delivered_amount": "99.00"}}
        return None

    pool_mm = _FakePool(outbox_mismatch_handler)
    with pytest.raises(StorageIntegrityError, match="OUTBOX_PAYLOAD_MISMATCH"):
        PostgresEnterpriseStore(pool=pool_mm, env="production").mark_payment_verified(
            tenant_id="tenant_a",
            end_to_end_id="E2E-3",
            tx_hash="tx3",
            delivered_amount="10.00",
            evidence={},
            outbox_payload=payload,
        )
    assert pool_mm.conn.rolled_back is True


def test_stale_fencing_token_records_audit_scoped_to_tenant():
    pool = _FakePool(lambda sql, params: None)  # UPDATE retorna None -> lease perdido
    wh = PostgresWebhookStore(pool=pool, env="production")

    updated = wh.mark_delivery_result(
        tenant_id="tenant_a",
        delivery_id="whd_1",
        worker_id="worker_old",
        fencing_token=1,
        status="DELIVERED",
        http_status=200,
    )
    assert updated is False
    executed = pool.cursor.executed
    assert "WHERE tenant_id = %s" in executed[0][0]
    assert "INSERT INTO audit_events" in executed[1][0]
    assert executed[1][1][0] == "tenant_a"
    assert "webhook.stale_fencing_token" in executed[1][0]


def test_tenant_isolation_in_list_queries():
    pool = _FakePool(lambda sql, params: [])
    PostgresEnterpriseStore(pool=pool, env="sandbox").list_payment_requests("tenant_a")
    PostgresWebhookStore(pool=pool, env="sandbox").list_endpoints("tenant_a")
    PostgresReconciliationStore(pool=pool, env="sandbox").list_discrepancies("tenant_a")
    PostgresReportStore(pool=pool, env="sandbox").list_reports("tenant_a")
    PostgresAuditStore(pool=pool, env="sandbox").list_events("tenant_a")

    for sql, params in pool.cursor.executed:
        assert "tenant_id = %s" in sql
        assert params[0] == "tenant_a"


def test_migrations_004_and_005_security_contracts():
    sql_004 = Path("migrations/004_tenants_api_keys_and_verifications.sql").read_text(encoding="utf-8")
    sql_005 = Path("migrations/005_outbox_and_global_audit.sql").read_text(encoding="utf-8")

    # Condición 3: NO hacer INSERT automático en tenants con 'development'
    assert "INSERT INTO tenants" not in sql_004
    assert "uq_verified_tx_per_network" in sql_004
    assert "fk_payment_verifications_request_tenant" in sql_004

    # Condición 2: OWNER rielx_owner y solo SELECT, INSERT para rielx_app
    assert "OWNER TO rielx_owner" in sql_005
    assert "GRANT SELECT, INSERT ON TABLE audit_events TO rielx_app" in sql_005
    assert "trg_audit_events_append_only" in sql_005
