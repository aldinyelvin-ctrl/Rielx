"""Pruebas de selección explícita de backend de almacenamiento en agent_b_api."""

import pytest

import agent_b_api
from payment_store import PaymentStore
from postgres_payment_store import PostgresPaymentStore


def test_resolve_payment_store_defaults_to_sqlite(monkeypatch):
    monkeypatch.delenv("RIELX_STORAGE_BACKEND", raising=False)
    monkeypatch.delenv("RIELX_DEV_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)

    store = agent_b_api.resolve_payment_store()
    assert isinstance(store, PaymentStore)


def test_resolve_payment_store_postgres_with_dsn(monkeypatch):
    monkeypatch.setenv("RIELX_STORAGE_BACKEND", "postgres")
    monkeypatch.setenv(
        "RIELX_DEV_DATABASE_URL",
        "postgresql://rielx_dev_app@127.0.0.1:5432/rielx_development",
    )

    store = agent_b_api.resolve_payment_store()
    assert isinstance(store, PostgresPaymentStore)


def test_resolve_payment_store_postgres_without_dsn_raises(monkeypatch):
    monkeypatch.setenv("RIELX_STORAGE_BACKEND", "postgres")
    monkeypatch.delenv("RIELX_DEV_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)

    with pytest.raises(ValueError, match="RIELX_DEV_DATABASE_URL o DATABASE_URL requerido"):
        agent_b_api.resolve_payment_store()


def test_resolve_payment_store_unsupported_backend_raises(monkeypatch):
    monkeypatch.setenv("RIELX_STORAGE_BACKEND", "redis")

    with pytest.raises(ValueError, match="Backend de almacenamiento no soportado"):
        agent_b_api.resolve_payment_store()
