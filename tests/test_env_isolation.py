"""Pruebas de aislamiento entre entornos development y sandbox (Fase 4)."""

import pytest

import agent_b_api
from postgres_payment_store import PostgresPaymentStore


def test_sandbox_never_uses_development_dsn(monkeypatch):
    monkeypatch.setenv("RIELX_STORAGE_BACKEND", "postgres")
    monkeypatch.setenv("RIELX_ENV", "sandbox")
    monkeypatch.setenv(
        "RIELX_DEV_DATABASE_URL",
        "postgresql://rielx_dev_app@127.0.0.1:5432/rielx_development",
    )
    monkeypatch.delenv("RIELX_SANDBOX_DATABASE_URL", raising=False)

    with pytest.raises(ValueError, match="RIELX_SANDBOX_DATABASE_URL requerido"):
        agent_b_api.resolve_payment_store()


def test_sandbox_uses_only_sandbox_dsn(monkeypatch):
    monkeypatch.setenv("RIELX_STORAGE_BACKEND", "postgres")
    monkeypatch.setenv("RIELX_ENV", "sandbox")
    monkeypatch.setenv(
        "RIELX_DEV_DATABASE_URL",
        "postgresql://rielx_dev_app@127.0.0.1:5432/rielx_development",
    )
    monkeypatch.setenv(
        "RIELX_SANDBOX_DATABASE_URL",
        "postgresql://rielx_sandbox_app@127.0.0.1:5432/rielx_sandbox",
    )

    store = agent_b_api.resolve_payment_store()
    assert isinstance(store, PostgresPaymentStore)
    assert "rielx_sandbox" in store._dsn
    assert "rielx_development" not in store._dsn


def test_development_never_uses_sandbox_dsn(monkeypatch):
    monkeypatch.setenv("RIELX_STORAGE_BACKEND", "postgres")
    monkeypatch.setenv("RIELX_ENV", "development")
    monkeypatch.delenv("RIELX_DEV_DATABASE_URL", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.setenv(
        "RIELX_SANDBOX_DATABASE_URL",
        "postgresql://rielx_sandbox_app@127.0.0.1:5432/rielx_sandbox",
    )

    with pytest.raises(ValueError, match="RIELX_DEV_DATABASE_URL o DATABASE_URL requerido"):
        agent_b_api.resolve_payment_store()
