"""Implementación PostgreSQL de PaymentStoreProtocol para Rielx (CORE-003)."""

from __future__ import annotations

import json
import re
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from functools import wraps
from typing import Any

import psycopg
from psycopg.rows import dict_row

from db_pool import validate_pool_requirement
from storage_contract import (
    StorageConflictError,
    StorageIntegrityError,
    StorageUnavailableError,
)

_TX_HASH_RE = re.compile(r"^[0-9A-Fa-f]{64}$")


def _json_default(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return str(obj)
    raise TypeError(f"Object of type {type(obj).__name__} is not JSON serializable")


def _reject_float(value: Any, path: str = "payload") -> None:
    if isinstance(value, float):
        raise ValueError(f"Float no permitido en {path}; use Decimal o string")
    if isinstance(value, dict):
        for k, v in value.items():
            _reject_float(v, f"{path}.{k}")
    elif isinstance(value, (list, tuple)):
        for idx, item in enumerate(value):
            _reject_float(item, f"{path}[{idx}]")


def _normalize_hash(tx_hash: str) -> str:
    if not isinstance(tx_hash, str) or not _TX_HASH_RE.fullmatch(tx_hash.strip()):
        raise ValueError("tx_hash debe ser un hash hexadecimal de 64 caracteres")
    return tx_hash.strip().upper()


def _validate_identifier(value: str, field: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{field} debe ser una cadena no vacía")
    return value.strip()


def _ms_to_utc(now_ms: int | None) -> datetime:
    if now_ms is None:
        return datetime.now(timezone.utc)
    if not isinstance(now_ms, int) or isinstance(now_ms, bool) or now_ms < 0:
        raise ValueError("now_ms debe ser un entero no negativo")
    return datetime.fromtimestamp(now_ms / 1000.0, tz=timezone.utc)


def _map_pg_errors(func):
    """Mapea excepciones de psycopg a errores del contrato de almacenamiento."""

    @wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except (
            psycopg.errors.UniqueViolation,
            psycopg.errors.SerializationFailure,
            psycopg.errors.DeadlockDetected,
        ) as exc:
            raise StorageConflictError(str(exc)) from exc
        except (
            psycopg.errors.ForeignKeyViolation,
            psycopg.errors.CheckViolation,
            psycopg.errors.NotNullViolation,
            psycopg.IntegrityError,
        ) as exc:
            raise StorageIntegrityError(str(exc)) from exc
        except psycopg.Error as exc:
            raise StorageUnavailableError(str(exc)) from exc

    return wrapper


class PostgresPaymentStore:
    """Almacenamiento CORE-003 sobre PostgreSQL 16+ cumpliendo PaymentStoreProtocol."""

    def __init__(
        self,
        dsn: str | None = None,
        *,
        pool: Any | None = None,
        env: str = "development",
        connect_timeout: int = 5,
    ):
        self._env = validate_pool_requirement(env=env, pool=pool)
        if pool is None and (not isinstance(dsn, str) or not dsn.strip()):
            raise ValueError("dsn o pool requerido")
        self._dsn = dsn.strip() if isinstance(dsn, str) else None
        self._pool = pool
        self._connect_timeout = connect_timeout

    @contextmanager
    def _connection(self):
        if self._pool is not None:
            with self._pool.connection() as conn:
                try:
                    yield conn
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
            return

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

    @_map_pg_errors
    def create_delivery(
        self,
        tx_hash: str,
        request_id: str,
        resource_id: str,
    ) -> dict[str, Any]:
        norm_hash = _normalize_hash(tx_hash)
        req_id = _validate_identifier(request_id, "request_id")
        res_id = _validate_identifier(resource_id, "resource_id")

        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO consumed_payments (tx_hash)
                    VALUES (%s)
                    ON CONFLICT (tx_hash) DO NOTHING
                    """,
                    (norm_hash,),
                )
                cur.execute(
                    """
                    INSERT INTO payment_deliveries (
                        tx_hash, request_id, resource_id, status
                    )
                    VALUES (%s, %s, %s, 'PENDING')
                    ON CONFLICT (tx_hash) DO NOTHING
                    RETURNING tx_hash, request_id, resource_id, status,
                              response_json, fencing_token, attempt_count
                    """,
                    (norm_hash, req_id, res_id),
                )
                inserted = cur.fetchone()
                if inserted is not None:
                    cur.execute(
                        """
                        INSERT INTO payment_delivery_events (
                            tx_hash, event_type, status, details
                        )
                        VALUES (%s, 'DELIVERY_CREATED', 'PENDING', %s::jsonb)
                        """,
                        (
                            norm_hash,
                            json.dumps(
                                {"request_id": req_id, "resource_id": res_id}
                            ),
                        ),
                    )
                    return {
                        "result": "created",
                        "tx_hash": inserted["tx_hash"],
                        "request_id": inserted["request_id"],
                        "resource_id": inserted["resource_id"],
                        "status": inserted["status"],
                        "response": inserted["response_json"],
                    }

                cur.execute(
                    """
                    SELECT tx_hash, request_id, resource_id, status, response_json
                    FROM payment_deliveries
                    WHERE tx_hash = %s
                    """,
                    (norm_hash,),
                )
                existing = cur.fetchone()
                if existing is None:
                    raise StorageIntegrityError(
                        f"Registro inconsistente para tx_hash={norm_hash}"
                    )

                if (
                    existing["request_id"] != req_id
                    or existing["resource_id"] != res_id
                ):
                    return {
                        "result": "conflict",
                        "tx_hash": existing["tx_hash"],
                        "request_id": existing["request_id"],
                        "resource_id": existing["resource_id"],
                        "status": existing["status"],
                        "response": existing["response_json"],
                    }

                return {
                    "result": "existing",
                    "tx_hash": existing["tx_hash"],
                    "request_id": existing["request_id"],
                    "resource_id": existing["resource_id"],
                    "status": existing["status"],
                    "response": existing["response_json"],
                }

    @_map_pg_errors
    def claim_delivery(
        self,
        tx_hash: str,
        worker_id: str,
        now_ms: int | None = None,
        lease_duration_ms: int = 30_000,
    ) -> dict[str, Any] | None:
        norm_hash = _normalize_hash(tx_hash)
        worker = _validate_identifier(worker_id, "worker_id")
        if (
            not isinstance(lease_duration_ms, int)
            or isinstance(lease_duration_ms, bool)
            or lease_duration_ms <= 0
        ):
            raise ValueError("lease_duration_ms debe ser un entero positivo")

        now_dt = _ms_to_utc(now_ms)
        expires_dt = now_dt + timedelta(milliseconds=lease_duration_ms)

        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT tx_hash, status, lease_owner, lease_expires_at,
                           fencing_token, attempt_count
                    FROM payment_deliveries
                    WHERE tx_hash = %s
                    FOR UPDATE
                    """,
                    (norm_hash,),
                )
                row = cur.fetchone()
                if row is None:
                    return None

                if row["status"] in ("DELIVERED", "FAILED"):
                    return None

                if (
                    row["status"] == "PROCESSING"
                    and row["lease_expires_at"] is not None
                    and row["lease_expires_at"] > now_dt
                ):
                    return None

                new_token = int(row["fencing_token"]) + 1
                new_attempts = int(row["attempt_count"]) + 1

                cur.execute(
                    """
                    UPDATE payment_deliveries
                    SET status = 'PROCESSING',
                        lease_owner = %s,
                        lease_expires_at = %s,
                        fencing_token = %s,
                        attempt_count = %s
                    WHERE tx_hash = %s
                      AND fencing_token = %s
                    RETURNING tx_hash, status, lease_owner, lease_expires_at,
                              fencing_token, attempt_count
                    """,
                    (
                        worker,
                        expires_dt,
                        new_token,
                        new_attempts,
                        norm_hash,
                        row["fencing_token"],
                    ),
                )
                updated = cur.fetchone()
                if updated is None:
                    raise StorageConflictError(
                        "Conflicto de concurrencia al reclamar lease"
                    )

                cur.execute(
                    """
                    INSERT INTO payment_delivery_events (
                        tx_hash, event_type, status, worker_id, fencing_token, details
                    )
                    VALUES (%s, 'LEASE_CLAIMED', 'PROCESSING', %s, %s, %s::jsonb)
                    """,
                    (
                        norm_hash,
                        worker,
                        new_token,
                        json.dumps({"attempt_count": new_attempts}),
                    ),
                )
                return {
                    "tx_hash": updated["tx_hash"],
                    "worker_id": updated["lease_owner"],
                    "fencing_token": updated["fencing_token"],
                    "attempt_count": updated["attempt_count"],
                    "lease_expires_at": updated["lease_expires_at"],
                }

    @_map_pg_errors
    def complete_delivery_with_lease(
        self,
        tx_hash: str,
        worker_id: str,
        fencing_token: int,
        response_data: dict[str, Any],
        now_ms: int | None = None,
    ) -> bool:
        norm_hash = _normalize_hash(tx_hash)
        worker = _validate_identifier(worker_id, "worker_id")
        if (
            not isinstance(fencing_token, int)
            or isinstance(fencing_token, bool)
            or fencing_token <= 0
        ):
            raise ValueError("fencing_token debe ser un entero positivo")
        if not isinstance(response_data, dict):
            raise TypeError("response_data debe ser un diccionario")
        _reject_float(response_data, "response_data")

        now_dt = _ms_to_utc(now_ms)
        payload_json = json.dumps(response_data, default=_json_default)

        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE payment_deliveries
                    SET status = 'DELIVERED',
                        response_json = %s::jsonb,
                        delivered_at = %s,
                        lease_owner = NULL,
                        lease_expires_at = NULL
                    WHERE tx_hash = %s
                      AND status = 'PROCESSING'
                      AND lease_owner = %s
                      AND fencing_token = %s
                      AND lease_expires_at > %s
                    RETURNING tx_hash
                    """,
                    (
                        payload_json,
                        now_dt,
                        norm_hash,
                        worker,
                        fencing_token,
                        now_dt,
                    ),
                )
                updated = cur.fetchone()
                if updated is None:
                    return False

                cur.execute(
                    """
                    INSERT INTO payment_delivery_events (
                        tx_hash, event_type, status, worker_id, fencing_token, details
                    )
                    VALUES (%s, 'DELIVERY_COMPLETED', 'DELIVERED', %s, %s, '{}'::jsonb)
                    """,
                    (norm_hash, worker, fencing_token),
                )
                return True

    @_map_pg_errors
    def get_delivery(self, tx_hash: str) -> dict[str, Any] | None:
        norm_hash = _normalize_hash(tx_hash)
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT tx_hash, request_id, resource_id, status,
                           response_json, created_at, delivered_at,
                           lease_owner, lease_expires_at,
                           fencing_token, attempt_count
                    FROM payment_deliveries
                    WHERE tx_hash = %s
                    """,
                    (norm_hash,),
                )
                row = cur.fetchone()
                if row is None:
                    return None
                return {
                    "tx_hash": row["tx_hash"],
                    "request_id": row["request_id"],
                    "resource_id": row["resource_id"],
                    "status": row["status"],
                    "response": row["response_json"],
                    "created_at": row["created_at"],
                    "delivered_at": row["delivered_at"],
                    "lease_owner": row["lease_owner"],
                    "lease_expires_at": row["lease_expires_at"],
                    "fencing_token": row["fencing_token"],
                    "attempt_count": row["attempt_count"],
                }

    @_map_pg_errors
    def get_delivery_events(self, tx_hash: str) -> list[dict[str, Any]]:
        norm_hash = _normalize_hash(tx_hash)
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, tx_hash, event_type, status, worker_id,
                           fencing_token, details, created_at
                    FROM payment_delivery_events
                    WHERE tx_hash = %s
                    ORDER BY id ASC
                    """,
                    (norm_hash,),
                )
                return list(cur.fetchall())
