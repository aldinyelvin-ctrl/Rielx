"""Pruebas unitarias y de integración/concurrencia para PostgresPaymentStore."""

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import os
import uuid

import psycopg
import pytest

from postgres_payment_store import PostgresPaymentStore
from storage_contract import (
    PaymentStoreProtocol,
    StorageConflictError,
    StorageIntegrityError,
    StorageUnavailableError,
)


def _live_dsn() -> str | None:
    return os.environ.get("RIELX_DEV_DATABASE_URL") or os.environ.get("DATABASE_URL")


def test_postgres_store_implements_protocol():
    store = PostgresPaymentStore("postgresql://rielx_dev_app@127.0.0.1:5432/rielx_development")
    assert isinstance(store, PaymentStoreProtocol)


def test_postgres_store_rejects_float_in_response():
    store = PostgresPaymentStore("postgresql://rielx_dev_app@127.0.0.1:5432/rielx_development")
    with pytest.raises(ValueError, match="Float no permitido"):
        store.complete_delivery_with_lease(
            "A" * 64,
            "worker-1",
            1,
            {"amount": 10.5},
        )


def test_postgres_store_maps_driver_errors(monkeypatch):
    store = PostgresPaymentStore("postgresql://rielx_dev_app@127.0.0.1:5432/rielx_development")

    def raise_unique(*args, **kwargs):
        raise psycopg.errors.UniqueViolation("duplicate key")

    monkeypatch.setattr(psycopg, "connect", raise_unique)
    with pytest.raises(StorageConflictError):
        store.get_delivery("A" * 64)

    def raise_integrity(*args, **kwargs):
        raise psycopg.errors.CheckViolation("check failed")

    monkeypatch.setattr(psycopg, "connect", raise_integrity)
    with pytest.raises(StorageIntegrityError):
        store.get_delivery("A" * 64)

    def raise_operational(*args, **kwargs):
        raise psycopg.OperationalError("connection refused")

    monkeypatch.setattr(psycopg, "connect", raise_operational)
    with pytest.raises(StorageUnavailableError):
        store.get_delivery("A" * 64)


@pytest.mark.skipif(_live_dsn() is None, reason="RIELX_DEV_DATABASE_URL/DATABASE_URL no configurado")
def test_postgres_live_idempotency_concurrency_fencing_and_append_only():
    dsn = _live_dsn()
    assert dsn is not None
    store = PostgresPaymentStore(dsn)
    tx_hash = uuid.uuid4().hex + uuid.uuid4().hex
    req_id = str(uuid.uuid4())

    created = store.create_delivery(tx_hash, req_id, "res-1")
    assert created["result"] == "created"
    assert store.create_delivery(tx_hash, req_id, "res-1")["result"] == "existing"
    assert store.create_delivery(tx_hash, str(uuid.uuid4()), "res-1")["result"] == "conflict"

    def try_claim(idx: int):
        return store.claim_delivery(tx_hash, f"worker-{idx}", now_ms=1_000_000, lease_duration_ms=5_000)

    with ThreadPoolExecutor(max_workers=4) as pool:
        claims = [c for c in pool.map(try_claim, range(4)) if c is not None]
    assert len(claims) == 1
    first_claim = claims[0]

    # Lease vencido: nuevo worker reclama con fencing_token incrementado
    second_claim = store.claim_delivery(tx_hash, "worker-new", now_ms=1_006_000, lease_duration_ms=5_000)
    assert second_claim is not None
    assert second_claim["fencing_token"] > first_claim["fencing_token"]

    # Worker obsoleto no puede completar
    assert not store.complete_delivery_with_lease(
        tx_hash,
        first_claim["worker_id"],
        first_claim["fencing_token"],
        {"amount": Decimal("12.340000")},
        now_ms=1_007_000,
    )

    # Worker vigente completa con Decimal preservado como string
    assert store.complete_delivery_with_lease(
        tx_hash,
        second_claim["worker_id"],
        second_claim["fencing_token"],
        {"amount": Decimal("12.340000")},
        now_ms=1_007_000,
    )
    saved = store.get_delivery(tx_hash)
    assert saved is not None
    assert saved["status"] == "DELIVERED"
    assert saved["response"] == {"amount": "12.340000"}

    # Append-only en payment_delivery_events
    with psycopg.connect(dsn) as conn:
        with pytest.raises(psycopg.Error):
            conn.execute("DELETE FROM payment_delivery_events WHERE tx_hash = %s", (tx_hash.upper(),))
