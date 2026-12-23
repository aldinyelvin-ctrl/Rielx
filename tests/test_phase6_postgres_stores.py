"""Pruebas unitarias de los adaptadores PostgreSQL de Fase 6."""

import psycopg
import pytest

from phase6_postgres_stores import (
    PostgresReconciliationStore,
    PostgresReportStore,
    PostgresWebhookStore,
    ReconciliationStoreProtocol,
    ReportStoreProtocol,
    WebhookStoreProtocol,
)
from storage_contract import (
    StorageConflictError,
    StorageIntegrityError,
    StorageUnavailableError,
)

DSN = "postgresql://rielx_dev_app@127.0.0.1:5432/rielx_development"


def test_phase6_stores_implement_protocols():
    assert isinstance(PostgresWebhookStore(DSN), WebhookStoreProtocol)
    assert isinstance(PostgresReconciliationStore(DSN), ReconciliationStoreProtocol)
    assert isinstance(PostgresReportStore(DSN), ReportStoreProtocol)


def test_phase6_stores_reject_float():
    wh = PostgresWebhookStore(DSN)
    with pytest.raises(ValueError, match="Float no permitido"):
        wh.save_delivery(
            {
                "delivery_id": "whd_1",
                "event_id": "evt_1",
                "endpoint_id": "ep_1",
                "event_type": "payment.confirmed",
                "payload": {"amount": 10.5},
                "attempt": 1,
                "status": "PENDING",
            }
        )

    rec = PostgresReconciliationStore(DSN)
    with pytest.raises(ValueError, match="Float no permitido"):
        rec.save_run(
            {
                "run_id": "rec_1",
                "checked_payments": 1,
                "checked_requests": 1,
                "discrepancies": [
                    {
                        "id": "disc_1",
                        "type": "AMOUNT_MISMATCH",
                        "description": "diff",
                        "evidence": {"amount": 1.25},
                    }
                ],
            }
        )

    rep = PostgresReportStore(DSN)
    with pytest.raises(ValueError, match="Float no permitido"):
        rep.save_report_metadata(
            {
                "id": "rep_1",
                "category": "FEES",
                "period_start": "2026-12-01",
                "period_end": "2026-12-31",
                "format": "JSON",
                "total_records": 1,
                "extra": 0.5,
            }
        )


def test_phase6_stores_map_driver_errors(monkeypatch):
    wh = PostgresWebhookStore(DSN)

    def raise_unique(*args, **kwargs):
        raise psycopg.errors.UniqueViolation("dup")

    monkeypatch.setattr(psycopg, "connect", raise_unique)
    with pytest.raises(StorageConflictError):
        wh.save_endpoint(
            {
                "id": "ep_1",
                "tenant_id": "t1",
                "url": "https://example.com",
                "active_secret": "sec",
            }
        )

    def raise_check(*args, **kwargs):
        raise psycopg.errors.CheckViolation("check")

    monkeypatch.setattr(psycopg, "connect", raise_check)
    with pytest.raises(StorageIntegrityError):
        wh.save_endpoint(
            {
                "id": "ep_1",
                "tenant_id": "t1",
                "url": "https://example.com",
                "active_secret": "sec",
            }
        )

    def raise_op(*args, **kwargs):
        raise psycopg.OperationalError("down")

    monkeypatch.setattr(psycopg, "connect", raise_op)
    with pytest.raises(StorageUnavailableError):
        wh.save_endpoint(
            {
                "id": "ep_1",
                "tenant_id": "t1",
                "url": "https://example.com",
                "active_secret": "sec",
            }
        )
