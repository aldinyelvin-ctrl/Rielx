"""Adaptadores PostgreSQL para módulos operativos de Fase 6 (webhooks, conciliación, reportes)."""

from __future__ import annotations

import json
from contextlib import contextmanager
from decimal import Decimal
from functools import wraps
from typing import Any, Protocol, runtime_checkable

import psycopg
from psycopg.rows import dict_row

from storage_contract import (
    StorageConflictError,
    StorageIntegrityError,
    StorageUnavailableError,
)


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


def _map_pg_errors(func):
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


@runtime_checkable
class WebhookStoreProtocol(Protocol):
    def save_endpoint(self, endpoint: dict[str, Any]) -> None:
        ...

    def save_delivery(self, delivery: dict[str, Any]) -> None:
        ...


@runtime_checkable
class ReconciliationStoreProtocol(Protocol):
    def save_run(self, run: dict[str, Any]) -> None:
        ...


@runtime_checkable
class ReportStoreProtocol(Protocol):
    def save_report_metadata(self, metadata: dict[str, Any]) -> None:
        ...


class _BasePostgresStore:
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


class PostgresWebhookStore(_BasePostgresStore):
    @_map_pg_errors
    def save_endpoint(self, endpoint: dict[str, Any]) -> None:
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO webhook_endpoints (
                        id, tenant_id, url, active_secret, previous_secret, enabled
                    )
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (id) DO UPDATE SET
                        url = EXCLUDED.url,
                        active_secret = EXCLUDED.active_secret,
                        previous_secret = EXCLUDED.previous_secret,
                        enabled = EXCLUDED.enabled
                    """,
                    (
                        endpoint["id"],
                        endpoint["tenant_id"],
                        endpoint["url"],
                        endpoint["active_secret"],
                        endpoint.get("previous_secret"),
                        endpoint.get("enabled", True),
                    ),
                )

    @_map_pg_errors
    def save_delivery(self, delivery: dict[str, Any]) -> None:
        _reject_float(delivery.get("payload", {}), "delivery.payload")
        payload_json = json.dumps(delivery.get("payload", {}), default=_json_default)
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO webhook_deliveries (
                        delivery_id, event_id, endpoint_id, event_type,
                        payload, attempt, status
                    )
                    VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s)
                    ON CONFLICT (delivery_id) DO NOTHING
                    """,
                    (
                        delivery["delivery_id"],
                        delivery["event_id"],
                        delivery["endpoint_id"],
                        delivery["event_type"],
                        payload_json,
                        delivery["attempt"],
                        delivery["status"],
                    ),
                )


class PostgresReconciliationStore(_BasePostgresStore):
    @_map_pg_errors
    def save_run(self, run: dict[str, Any]) -> None:
        discrepancies = run.get("discrepancies", ())
        for disc in discrepancies:
            _reject_float(disc.get("evidence", {}), "discrepancy.evidence")

        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO reconciliation_runs (
                        run_id, checked_payments, checked_requests
                    )
                    VALUES (%s, %s, %s)
                    ON CONFLICT (run_id) DO NOTHING
                    """,
                    (
                        run["run_id"],
                        run["checked_payments"],
                        run["checked_requests"],
                    ),
                )
                for disc in discrepancies:
                    cur.execute(
                        """
                        INSERT INTO reconciliation_discrepancies (
                            id, run_id, type, description,
                            related_payment_id, related_request_id,
                            evidence, status
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s::jsonb, %s)
                        ON CONFLICT (id) DO NOTHING
                        """,
                        (
                            disc["id"],
                            run["run_id"],
                            disc["type"],
                            disc["description"],
                            disc.get("related_payment_id"),
                            disc.get("related_request_id"),
                            json.dumps(disc.get("evidence", {}), default=_json_default),
                            disc.get("status", "OPEN"),
                        ),
                    )


class PostgresReportStore(_BasePostgresStore):
    @_map_pg_errors
    def save_report_metadata(self, metadata: dict[str, Any]) -> None:
        _reject_float(metadata, "report_metadata")
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO report_metadata (
                        id, category, period_start, period_end, format, total_records
                    )
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT (id) DO NOTHING
                    """,
                    (
                        metadata["id"],
                        metadata["category"],
                        metadata["period_start"],
                        metadata["period_end"],
                        metadata["format"],
                        metadata["total_records"],
                    ),
                )
