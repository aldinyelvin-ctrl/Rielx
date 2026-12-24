"""Pruebas PR 2: migración 008 expand-only y soporte de metadatos de cifrado en stores."""

from __future__ import annotations

import os
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from phase6_postgres_stores import PostgresWebhookStore
from tenant_auth_store import PostgresTenantAuthStore

SENSITIVE_KEYS = frozenset(
    {
        "secret",
        "active_secret",
        "previous_secret",
        "secret_ciphertext",
        "secret_nonce",
        "active_secret_ciphertext",
        "active_secret_nonce",
        "previous_secret_ciphertext",
        "previous_secret_nonce",
        "kms_key_ref",
        "signature",
    }
)


class _RecordingCursor:
    def __init__(self, state: dict[str, Any]) -> None:
        self._state = state
        self._row: dict[str, Any] | None = None
        self._rows: list[dict[str, Any]] = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql: str, params: tuple[Any, ...] = ()):
        self._state["queries"].append((sql, params))
        if "INSERT INTO api_keys" in sql:
            self._row = {
                "key_id": params[0],
                "tenant_id": params[1],
                "key_prefix": params[2],
                "key_version": params[4],
                "role": params[8],
                "revoked_at": None,
                "expires_at": params[9],
                "created_at": "2026-12-24T00:00:00+00:00",
            }
        elif "FROM api_keys" in sql and "secret_ciphertext" in sql:
            self._row = {
                "key_id": params[0],
                "tenant_id": "t1",
                "key_prefix": "rk_12345",
                "secret_ciphertext": "CT_VAL",
                "secret_nonce": "NONCE_VAL",
                "encryption_alg": "AES-256-GCM",
                "kms_key_ref": "kms://key-1",
                "key_version": "v2",
                "role": "DEVELOPER",
                "expires_at": None,
            }
        elif "FROM api_keys" in sql:
            self._rows = [
                {
                    "key_id": "k1",
                    "tenant_id": params[0],
                    "key_prefix": "rk_12345",
                    "key_version": "v2",
                    "role": "DEVELOPER",
                    "revoked_at": None,
                    "expires_at": None,
                    "created_at": "2026-12-24T00:00:00+00:00",
                }
            ]
        elif "UPDATE webhook_endpoints" in sql and "RETURNING id" in sql:
            self._row = {"id": params[-1]}
        elif "FROM webhook_endpoints" in sql and "active_secret_ciphertext" in sql:
            self._row = {
                "id": params[1],
                "tenant_id": params[0],
                "url": "https://merchant.example/hook",
                "active_secret": "LEGACY_SEC",
                "active_secret_ciphertext": "WH_CT",
                "active_secret_nonce": "WH_NONCE",
                "secret_key_version": "v2",
                "encryption_alg": "AES-256-GCM",
                "kms_key_ref": "kms://wh-key-1",
                "enabled": True,
            }
        elif "FROM webhook_endpoints" in sql:
            self._rows = [
                {
                    "id": "whe_1",
                    "tenant_id": params[0],
                    "url": "https://merchant.example/hook",
                    "events": ["payment.verified"],
                    "enabled": True,
                    "created_at": "2026-12-24T00:00:00+00:00",
                    "has_active_secret": True,
                    "has_previous_secret": False,
                }
            ]
        elif "FROM webhook_deliveries" in sql:
            self._rows = [
                {
                    "delivery_id": "whd_1",
                    "event_id": "evt_1",
                    "endpoint_id": "whe_1",
                    "tenant_id": params[0],
                    "event_type": "payment.verified",
                    "payload": {},
                    "attempt": 1,
                    "status": "DELIVERED",
                    "http_status": 200,
                    "fencing_token": 1,
                    "last_error": None,
                    "created_at": "2026-12-24T00:00:00+00:00",
                }
            ]
        else:
            self._row = None
            self._rows = []

    def fetchone(self):
        return self._row

    def fetchall(self):
        return list(self._rows)


class _RecordingConn:
    def __init__(self, state: dict[str, Any]) -> None:
        self._state = state

    def cursor(self):
        return _RecordingCursor(self._state)

    def commit(self):
        return None

    def rollback(self):
        return None


class _RecordingPool:
    def __init__(self) -> None:
        self.state: dict[str, Any] = {"queries": []}

    @contextmanager
    def connection(self):
        yield _RecordingConn(self.state)


def test_migration_008_is_additive_and_idempotent_contract():
    mig_path = (
        Path(__file__).resolve().parent.parent
        / "migrations"
        / "008_secret_encryption_metadata.sql"
    )
    assert mig_path.is_file()
    sql = mig_path.read_text(encoding="utf-8")

    # Expand-only: nunca elimina columnas ni tablas legacy
    assert "DROP COLUMN" not in sql.upper()
    assert "DROP TABLE" not in sql.upper()

    # Columnas requeridas
    for col in (
        "secret_nonce",
        "encryption_alg",
        "kms_key_ref",
        "active_secret_ciphertext",
        "active_secret_nonce",
        "previous_secret_ciphertext",
        "previous_secret_nonce",
        "secret_key_version",
    ):
        assert f"ADD COLUMN IF NOT EXISTS {col}" in sql

    # Constraints idempotentes con pg_constraint
    assert "chk_api_keys_encryption_alg" in sql
    assert "chk_webhook_endpoints_encryption_alg" in sql
    assert "pg_constraint" in sql
    assert "008_secret_encryption_metadata" in sql


def test_tenant_auth_store_supports_encryption_metadata_without_leaking():
    pool = _RecordingPool()
    store = PostgresTenantAuthStore(pool=pool, env="sandbox")

    with pytest.raises(ValueError, match="encryption_alg"):
        store.create_api_key(
            key_id="k_bad",
            tenant_id="t1",
            key_prefix="rk_bad",
            secret_ciphertext="CT",
            role="DEVELOPER",
            encryption_alg="UNSUPPORTED_ALG",
        )

    created = store.create_api_key(
        key_id="k1",
        tenant_id="t1",
        key_prefix="rk_12345",
        secret_ciphertext="CT_VAL",
        secret_nonce="NONCE_VAL",
        encryption_alg="AES-256-GCM",
        kms_key_ref="kms://key-1",
        key_version="v2",
        role="DEVELOPER",
    )
    assert not (SENSITIVE_KEYS & set(created.keys()))

    # audit_events.details nunca incluye ciphertext, nonce ni kms_key_ref
    audit_calls = [q for q in pool.state["queries"] if "INSERT INTO audit_events" in q[0]]
    assert len(audit_calls) == 1
    audit_details = audit_calls[0][1][-1]
    assert "CT_VAL" not in audit_details
    assert "NONCE_VAL" not in audit_details
    assert "kms://key-1" not in audit_details
    assert "AES-256-GCM" in audit_details

    # list_api_keys no expone metadatos sensibles
    listed = store.list_api_keys("t1")
    assert len(listed) == 1
    assert not (SENSITIVE_KEYS & set(listed[0].keys()))

    # get_active_api_key (uso interno) sí retorna metadatos para descifrar HMAC
    active = store.get_active_api_key("k1")
    assert active is not None
    assert active["secret_nonce"] == "NONCE_VAL"
    assert active["encryption_alg"] == "AES-256-GCM"
    assert active["kms_key_ref"] == "kms://key-1"


def test_webhook_store_supports_encryption_metadata_and_in_flight_deliveries():
    pool = _RecordingPool()
    store = PostgresWebhookStore(pool=pool, env="sandbox")

    with pytest.raises(ValueError, match="encryption_alg"):
        store.save_endpoint(
            {
                "id": "whe_bad",
                "tenant_id": "t1",
                "url": "https://merchant.example/hook",
                "active_secret": "LEGACY",
                "encryption_alg": "INVALID",
            }
        )

    store.save_endpoint(
        {
            "id": "whe_1",
            "tenant_id": "t1",
            "url": "https://merchant.example/hook",
            "active_secret": "LEGACY_SEC",
            "active_secret_ciphertext": "WH_CT",
            "active_secret_nonce": "WH_NONCE",
            "secret_key_version": "v2",
            "encryption_alg": "AES-256-GCM",
            "kms_key_ref": "kms://wh-key-1",
        }
    )

    assert store.rotate_endpoint_secret(
        tenant_id="t1",
        endpoint_id="whe_1",
        new_secret="NEW_LEGACY",
        new_secret_ciphertext="NEW_CT",
        new_secret_nonce="NEW_NONCE",
        new_key_version="v3",
        encryption_alg="KMS_ENVELOPE",
        kms_key_ref="kms://wh-key-2",
    )

    # Auditoría de rotación nunca incluye secretos, ciphertext, nonce ni kms_key_ref
    audit_calls = [q for q in pool.state["queries"] if "webhook_endpoint.secret_rotated" in q[0]]
    assert len(audit_calls) == 1
    details = audit_calls[0][1][-1]
    assert "NEW_LEGACY" not in details
    assert "NEW_CT" not in details
    assert "NEW_NONCE" not in details
    assert "kms://wh-key-2" not in details
    assert "v3" in details

    # Entregas en vuelo aceptan secret_key_version=None sin fallar
    store.save_delivery(
        {
            "delivery_id": "whd_inflight",
            "event_id": "evt_1",
            "endpoint_id": "whe_1",
            "tenant_id": "t1",
            "event_type": "payment.verified",
            "payload": {"ok": True},
            "attempt": 0,
            "status": "PENDING",
        }
    )

    # list_endpoints y list_deliveries no exponen campos sensibles
    assert not (SENSITIVE_KEYS & set(store.list_endpoints("t1")[0].keys()))
    assert not (SENSITIVE_KEYS & set(store.list_deliveries("t1")[0].keys()))

    # get_endpoint_for_dispatch (interno) sí entrega metadatos de cifrado
    dispatch = store.get_endpoint_for_dispatch("t1", "whe_1")
    assert dispatch is not None
    assert dispatch["active_secret_ciphertext"] == "WH_CT"
    assert dispatch["active_secret_nonce"] == "WH_NONCE"
    assert dispatch["secret_key_version"] == "v2"
    assert dispatch["encryption_alg"] == "AES-256-GCM"


@pytest.mark.skipif(
    not os.environ.get("RIELX_DEV_DATABASE_URL"),
    reason="RIELX_DEV_DATABASE_URL no configurado en esta sesión",
)
def test_live_postgres_migration_008_idempotent_and_in_flight_compatible():
    from db_pool import create_connection_pool

    dsn = os.environ["RIELX_DEV_DATABASE_URL"]
    mig_sql = (
        Path(__file__).resolve().parent.parent
        / "migrations"
        / "008_secret_encryption_metadata.sql"
    ).read_text(encoding="utf-8")

    pool = create_connection_pool(dsn, min_size=1, max_size=4)
    try:
        # Ejecutar 2 veces (idempotencia)
        with pool.connection() as conn:
            conn.execute(mig_sql)
            conn.execute(mig_sql)
            conn.commit()

        tenant_id = f"t_pr2_{uuid.uuid4().hex[:8]}"
        t_store = PostgresTenantAuthStore(pool=pool, env="development")
        t_store.create_tenant(tenant_id=tenant_id, name="PR2 Live", environment="development")
        key_id = f"k_pr2_{uuid.uuid4().hex[:8]}"
        created = t_store.create_api_key(
            key_id=key_id,
            tenant_id=tenant_id,
            key_prefix=key_id[:8],
            secret_ciphertext="CT_LIVE",
            secret_nonce="NONCE_LIVE",
            encryption_alg="AES-256-GCM",
            kms_key_ref="kms://live-1",
            key_version="v2",
            role="DEVELOPER",
        )
        assert not (SENSITIVE_KEYS & set(created.keys()))
        active = t_store.get_active_api_key(key_id)
        assert active is not None
        assert active["secret_nonce"] == "NONCE_LIVE"
        assert active["encryption_alg"] == "AES-256-GCM"
        assert active["kms_key_ref"] == "kms://live-1"
    finally:
        pool.close()
