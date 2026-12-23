"""Contratos y adaptador PostgreSQL para Enterprise V1 (payment_requests e idempotency_keys)."""

from __future__ import annotations

import json
from contextlib import contextmanager
from typing import Any, Protocol, runtime_checkable

import psycopg
from psycopg.rows import dict_row


@runtime_checkable
class EnterpriseStoreProtocol(Protocol):
    """Contrato de persistencia para solicitudes de pago e idempotencia V1."""

    def get_idempotency(
        self, tenant_id: str, idempotency_key: str
    ) -> tuple[str, int, dict[str, Any]] | None:
        ...

    def save_payment_request_with_idempotency(
        self,
        *,
        tenant_id: str,
        idempotency_key: str,
        request_hash: str,
        payment_request: dict[str, Any],
        status_code: int,
        response_body: dict[str, Any],
    ) -> None:
        ...


class PostgresEnterpriseStore:
    """Persistencia durable V1 sobre PostgreSQL compatible con 002_enterprise_v1_postgres.sql."""

    def __init__(self, dsn: str, *, connect_timeout: int = 5) -> None:
        if not isinstance(dsn, str) or not dsn.strip():
            raise ValueError("dsn debe ser una cadena no vacía")
        self._dsn = dsn
        self._connect_timeout = connect_timeout

    @contextmanager
    def _connection(self):
        conn = psycopg.connect(
            self._dsn,
            connect_timeout=self._connect_timeout,
            row_factory=dict_row,
        )
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def get_idempotency(
        self, tenant_id: str, idempotency_key: str
    ) -> tuple[str, int, dict[str, Any]] | None:
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT request_hash, status_code, response_json
                    FROM idempotency_keys
                    WHERE tenant_id = %s AND idempotency_key = %s
                    """,
                    (tenant_id, idempotency_key),
                )
                row = cur.fetchone()
                if row is None:
                    return None
                return (
                    row["request_hash"],
                    int(row["status_code"]),
                    row["response_json"],
                )

    def save_payment_request_with_idempotency(
        self,
        *,
        tenant_id: str,
        idempotency_key: str,
        request_hash: str,
        payment_request: dict[str, Any],
        status_code: int,
        response_body: dict[str, Any],
    ) -> None:
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO payment_requests (
                        id, tenant_id, network, symbol, asset_id, amount,
                        internal_reference, commercial_reference, end_to_end_id,
                        return_url, status, expires_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (id) DO NOTHING
                    """,
                    (
                        payment_request["id"],
                        tenant_id,
                        payment_request["network"],
                        payment_request["symbol"],
                        payment_request["asset_id"],
                        payment_request["amount"],
                        payment_request["internal_reference"],
                        payment_request.get("commercial_reference"),
                        payment_request["end_to_end_id"],
                        payment_request.get("return_url"),
                        payment_request["status"],
                        payment_request["expires_at"],
                    ),
                )
                cur.execute(
                    """
                    INSERT INTO idempotency_keys (
                        tenant_id, idempotency_key, request_hash, status_code, response_json
                    )
                    VALUES (%s, %s, %s, %s, %s::jsonb)
                    ON CONFLICT (tenant_id, idempotency_key) DO NOTHING
                    """,
                    (
                        tenant_id,
                        idempotency_key,
                        request_hash,
                        status_code,
                        json.dumps(response_body),
                    ),
                )


# Contratos de persistencia pendientes para Movimiento 2 (tablas dedicadas en PostgreSQL):
# - WebhookStoreProtocol: endpoints por tenant, secretos rotados y log de entregas.
# - ReconciliationStoreProtocol: ejecuciones de conciliación y discrepancias (solo lectura).
# - ReportStoreProtocol: metadatos de reportes generados y programaciones.
