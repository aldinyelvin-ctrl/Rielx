"""Pruebas del contrato de almacenamiento independiente del motor (Fase 1)."""

import sqlite3
import uuid
from unittest.mock import MagicMock

import agent_b_api
from migrations.core003_runner import create_core003_database
from payment_models import PaymentRequest, PaymentVerificationResult
from payment_store import PaymentStore
from storage_contract import (
    PaymentStoreProtocol,
    StorageConflictError,
    StorageIntegrityError,
    StorageUnavailableError,
)


def test_payment_store_implements_protocol(tmp_path):
    db_path = tmp_path / "contract.sqlite3"
    create_core003_database(db_path)
    store = PaymentStore(str(db_path))
    assert isinstance(store, PaymentStoreProtocol)


def test_agent_b_api_has_no_sqlite3_dependency():
    assert not hasattr(agent_b_api, "sqlite3")


def test_payment_store_maps_sqlite_errors(tmp_path, monkeypatch):
    db_path = tmp_path / "errors.sqlite3"
    create_core003_database(db_path)
    store = PaymentStore(str(db_path))

    def raise_operational_error():
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "_connect", raise_operational_error)

    try:
        store.get_delivery("A" * 64)
        assert False, "Expected StorageUnavailableError"
    except StorageUnavailableError as exc:
        assert "database is locked" in str(exc)

    def raise_integrity_error():
        raise sqlite3.IntegrityError("UNIQUE constraint failed")

    monkeypatch.setattr(store, "_connect", raise_integrity_error)

    try:
        store.create_delivery("A" * 64, str(uuid.uuid4()), "resource-1")
        assert False, "Expected StorageIntegrityError"
    except StorageIntegrityError as exc:
        assert "UNIQUE constraint failed" in str(exc)


def test_agent_b_api_handles_storage_errors_as_503():
    engine = MagicMock()
    engine.verify_payment.return_value = PaymentVerificationResult(
        verified=True,
        reason="ok",
        tx_hash="A" * 64,
        transaction_result="tesSUCCESS",
        delivered_amount="1000",
        ledger_index=123,
    )

    failing_store = MagicMock(spec=PaymentStoreProtocol)
    failing_store.create_delivery.side_effect = StorageUnavailableError("pg down")

    app = agent_b_api.create_agent_b_app(
        engine=engine,
        required_payment=MagicMock(),
        resource_id="resource-1",
        payment_store=failing_store,
    )

    client = app.test_client()
    response = client.get(
        "/resource",
        headers={
            agent_b_api.PAYMENT_HEADER: "A" * 64,
            agent_b_api.REQUEST_ID_HEADER: str(uuid.uuid4()),
        },
    )
    assert response.status_code == 503
    assert response.get_json() == {"error": "payment_store_unavailable"}

    failing_store.create_delivery.side_effect = None
    failing_store.create_delivery.return_value = {"result": "created", "status": "PENDING"}
    failing_store.claim_delivery.side_effect = StorageConflictError("lease conflict")

    response_claim = client.get(
        "/resource",
        headers={
            agent_b_api.PAYMENT_HEADER: "A" * 64,
            agent_b_api.REQUEST_ID_HEADER: str(uuid.uuid4()),
        },
    )
    assert response_claim.status_code == 503
    assert response_claim.get_json() == {"error": "payment_store_unavailable"}
