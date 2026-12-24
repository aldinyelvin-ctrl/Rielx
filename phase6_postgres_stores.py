"""Adaptadores PostgreSQL para módulos operativos de Fase 6 (webhooks/outbox, conciliación, reportes)."""

from __future__ import annotations

import json
from contextlib import contextmanager
from decimal import Decimal
from functools import wraps
from typing import Any, Protocol, runtime_checkable

import psycopg
from psycopg.rows import dict_row

from db_pool import validate_pool_requirement
from storage_contract import (
    StorageConflictError,
    StorageIntegrityError,
    StorageUnavailableError,
)

VALID_ENCRYPTION_ALGS: frozenset[str] = frozenset(
    {"LEGACY_PLAIN", "AES-256-GCM", "KMS_ENVELOPE"}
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
    def __init__(
        self,
        dsn: str | None = None,
        *,
        pool: Any | None = None,
        env: str = "development",
        connect_timeout: int = 5,
    ) -> None:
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


class PostgresWebhookStore(_BasePostgresStore):
    @_map_pg_errors
    def save_endpoint(self, endpoint: dict[str, Any]) -> None:
        events = endpoint.get("events", ["payment.verified"])
        encryption_alg = endpoint.get("encryption_alg", "LEGACY_PLAIN")
        if encryption_alg not in VALID_ENCRYPTION_ALGS:
            raise ValueError(f"encryption_alg inválido: {encryption_alg}")
        secret_key_version = endpoint.get("secret_key_version", "v1")
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO webhook_endpoints (
                        id, tenant_id, url, active_secret, previous_secret,
                        active_secret_ciphertext, active_secret_nonce,
                        previous_secret_ciphertext, previous_secret_nonce,
                        secret_key_version, encryption_alg, kms_key_ref,
                        enabled, events
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                    ON CONFLICT (id) DO UPDATE SET
                        url = EXCLUDED.url,
                        active_secret = EXCLUDED.active_secret,
                        previous_secret = EXCLUDED.previous_secret,
                        active_secret_ciphertext = EXCLUDED.active_secret_ciphertext,
                        active_secret_nonce = EXCLUDED.active_secret_nonce,
                        previous_secret_ciphertext = EXCLUDED.previous_secret_ciphertext,
                        previous_secret_nonce = EXCLUDED.previous_secret_nonce,
                        secret_key_version = EXCLUDED.secret_key_version,
                        encryption_alg = EXCLUDED.encryption_alg,
                        kms_key_ref = EXCLUDED.kms_key_ref,
                        enabled = EXCLUDED.enabled,
                        events = EXCLUDED.events
                    WHERE webhook_endpoints.tenant_id = EXCLUDED.tenant_id
                    """,
                    (
                        endpoint["id"],
                        endpoint["tenant_id"],
                        endpoint["url"],
                        endpoint["active_secret"],
                        endpoint.get("previous_secret"),
                        endpoint.get("active_secret_ciphertext"),
                        endpoint.get("active_secret_nonce"),
                        endpoint.get("previous_secret_ciphertext"),
                        endpoint.get("previous_secret_nonce"),
                        secret_key_version,
                        encryption_alg,
                        endpoint.get("kms_key_ref"),
                        endpoint.get("enabled", True),
                        json.dumps(events),
                    ),
                )

    @_map_pg_errors
    def list_endpoints(
        self,
        tenant_id: str,
        *,
        enabled_only: bool = False,
    ) -> list[dict[str, Any]]:
        clauses = ["tenant_id = %s"]
        params: list[Any] = [tenant_id]
        if enabled_only:
            clauses.append("enabled = TRUE")
        sql = (
            "SELECT id, tenant_id, url, events, enabled, created_at, "
            "(active_secret IS NOT NULL) AS has_active_secret, "
            "(previous_secret IS NOT NULL) AS has_previous_secret "
            f"FROM webhook_endpoints WHERE {' AND '.join(clauses)} "
            "ORDER BY created_at DESC"
        )
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, tuple(params))
                return list(cur.fetchall())

    @_map_pg_errors
    def get_endpoint_for_dispatch(
        self,
        tenant_id: str,
        endpoint_id: str,
    ) -> dict[str, Any] | None:
        """Obtiene credenciales del endpoint SOLO para uso interno del worker de despacho."""
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, tenant_id, url, active_secret,
                           active_secret_ciphertext, active_secret_nonce,
                           secret_key_version, encryption_alg, kms_key_ref,
                           enabled
                    FROM webhook_endpoints
                    WHERE tenant_id = %s AND id = %s
                    """,
                    (tenant_id, endpoint_id),
                )
                return cur.fetchone()

    @_map_pg_errors
    def rotate_endpoint_secret(
        self,
        *,
        tenant_id: str,
        endpoint_id: str,
        new_secret: str,
        new_secret_ciphertext: str | None = None,
        new_secret_nonce: str | None = None,
        new_key_version: str | None = None,
        encryption_alg: str | None = None,
        kms_key_ref: str | None = None,
        actor_type: str = "USER",
        actor_id: str = "system",
    ) -> bool:
        if encryption_alg is not None and encryption_alg not in VALID_ENCRYPTION_ALGS:
            raise ValueError(f"encryption_alg inválido: {encryption_alg}")
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE webhook_endpoints
                    SET previous_secret = active_secret,
                        active_secret = %s,
                        previous_secret_ciphertext = active_secret_ciphertext,
                        previous_secret_nonce = active_secret_nonce,
                        active_secret_ciphertext = COALESCE(%s, active_secret_ciphertext),
                        active_secret_nonce = COALESCE(%s, active_secret_nonce),
                        secret_key_version = COALESCE(%s, secret_key_version),
                        encryption_alg = COALESCE(%s, encryption_alg),
                        kms_key_ref = COALESCE(%s, kms_key_ref)
                    WHERE tenant_id = %s AND id = %s
                    RETURNING id
                    """,
                    (
                        new_secret,
                        new_secret_ciphertext,
                        new_secret_nonce,
                        new_key_version,
                        encryption_alg,
                        kms_key_ref,
                        tenant_id,
                        endpoint_id,
                    ),
                )
                if cur.fetchone() is None:
                    return False
                audit_details: dict[str, Any] = {}
                if new_key_version is not None:
                    audit_details["secret_key_version"] = new_key_version
                if encryption_alg is not None:
                    audit_details["encryption_alg"] = encryption_alg
                cur.execute(
                    """
                    INSERT INTO audit_events (
                        tenant_id, actor_type, actor_id, action,
                        resource_type, resource_id, details
                    )
                    VALUES (%s, %s, %s, 'webhook_endpoint.secret_rotated', 'WEBHOOK_ENDPOINT', %s, %s::jsonb)
                    """,
                    (tenant_id, actor_type, actor_id, endpoint_id, json.dumps(audit_details)),
                )
                return True

    @_map_pg_errors
    def save_delivery(self, delivery: dict[str, Any]) -> None:
        _reject_float(delivery.get("payload", {}), "delivery.payload")
        payload_json = json.dumps(delivery.get("payload", {}), default=_json_default)
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO webhook_deliveries (
                        delivery_id, event_id, endpoint_id, tenant_id, event_type,
                        payload, attempt, status, secret_key_version, next_attempt_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, NOW())
                    ON CONFLICT (event_id, endpoint_id) DO NOTHING
                    """,
                    (
                        delivery["delivery_id"],
                        delivery["event_id"],
                        delivery["endpoint_id"],
                        delivery.get("tenant_id"),
                        delivery["event_type"],
                        payload_json,
                        delivery["attempt"],
                        delivery["status"],
                        delivery.get("secret_key_version"),
                    ),
                )

    @_map_pg_errors
    def list_deliveries(
        self,
        tenant_id: str,
        *,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses = ["tenant_id = %s"]
        params: list[Any] = [tenant_id]
        if status:
            clauses.append("status = %s")
            params.append(status)
        params.append(max(1, min(limit, 500)))
        sql = (
            "SELECT delivery_id, event_id, endpoint_id, tenant_id, event_type, "
            "payload, attempt, status, http_status, fencing_token, last_error, created_at "
            f"FROM webhook_deliveries WHERE {' AND '.join(clauses)} "
            "ORDER BY created_at DESC LIMIT %s"
        )
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, tuple(params))
                return list(cur.fetchall())

    @_map_pg_errors
    def claim_outbox_deliveries(
        self,
        *,
        worker_id: str,
        limit: int = 10,
        lease_seconds: int = 30,
    ) -> list[dict[str, Any]]:
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    WITH candidates AS (
                        SELECT delivery_id
                        FROM webhook_deliveries
                        WHERE status IN ('PENDING', 'RETRYABLE')
                          AND next_attempt_at <= NOW()
                          AND (lease_expires_at IS NULL OR lease_expires_at <= NOW())
                        ORDER BY next_attempt_at ASC, delivery_id ASC
                        LIMIT %s
                        FOR UPDATE SKIP LOCKED
                    )
                    UPDATE webhook_deliveries d
                    SET locked_by = %s,
                        lease_expires_at = NOW() + make_interval(secs => %s),
                        fencing_token = d.fencing_token + 1,
                        attempt = d.attempt + 1
                    FROM candidates c
                    WHERE d.delivery_id = c.delivery_id
                    RETURNING d.delivery_id, d.event_id, d.endpoint_id, d.tenant_id,
                              d.event_type, d.payload, d.attempt, d.fencing_token
                    """,
                    (max(1, min(limit, 100)), worker_id, max(1, lease_seconds)),
                )
                return list(cur.fetchall())

    @_map_pg_errors
    def mark_delivery_result(
        self,
        *,
        tenant_id: str,
        delivery_id: str,
        worker_id: str,
        fencing_token: int,
        status: str,
        http_status: int | None = None,
        next_attempt_at: str | None = None,
        last_error: str | None = None,
    ) -> bool:
        """Completa o reprograma solo si el worker mantiene tenant, lease y fencing_token vigentes."""
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE webhook_deliveries
                    SET status = %s,
                        http_status = %s,
                        next_attempt_at = COALESCE(%s::timestamptz, next_attempt_at),
                        last_error = %s,
                        locked_by = NULL,
                        lease_expires_at = NULL
                    WHERE tenant_id = %s
                      AND delivery_id = %s
                      AND locked_by = %s
                      AND fencing_token = %s
                      AND lease_expires_at > NOW()
                    RETURNING delivery_id
                    """,
                    (
                        status,
                        http_status,
                        next_attempt_at,
                        last_error,
                        tenant_id,
                        delivery_id,
                        worker_id,
                        fencing_token,
                    ),
                )
                updated = cur.fetchone()
                if updated is not None:
                    return True

                # Lease perdido o fencing_token obsoleto: auditar sin modificar la entrega ni cruzar tenant.
                cur.execute(
                    """
                    INSERT INTO audit_events (
                        tenant_id, actor_type, actor_id, action,
                        resource_type, resource_id, details
                    )
                    VALUES (%s, 'WORKER', %s, 'webhook.stale_fencing_token', 'WEBHOOK_DELIVERY', %s, %s::jsonb)
                    """,
                    (
                        tenant_id,
                        worker_id,
                        delivery_id,
                        json.dumps(
                            {
                                "fencing_token": fencing_token,
                                "attempted_status": status,
                            }
                        ),
                    ),
                )
                return False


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
                        run_id, tenant_id, checked_payments, checked_requests
                    )
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (run_id) DO NOTHING
                    """,
                    (
                        run["run_id"],
                        run.get("tenant_id"),
                        run["checked_payments"],
                        run["checked_requests"],
                    ),
                )
                for disc in discrepancies:
                    cur.execute(
                        """
                        INSERT INTO reconciliation_discrepancies (
                            id, run_id, tenant_id, type, description,
                            related_payment_id, related_request_id,
                            evidence, status
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)
                        ON CONFLICT (id) DO NOTHING
                        """,
                        (
                            disc["id"],
                            run["run_id"],
                            run.get("tenant_id"),
                            disc["type"],
                            disc["description"],
                            disc.get("related_payment_id"),
                            disc.get("related_request_id"),
                            json.dumps(disc.get("evidence", {}), default=_json_default),
                            disc.get("status", "OPEN"),
                        ),
                    )

    @_map_pg_errors
    def record_discrepancy(
        self,
        *,
        tenant_id: str,
        discrepancy_id: str,
        run_id: str,
        disc_type: str,
        description: str,
        evidence: dict[str, Any],
        related_payment_id: str | None = None,
        related_request_id: str | None = None,
        actor_type: str = "SYSTEM",
        actor_id: str = "reconciler",
    ) -> None:
        _reject_float(evidence, "discrepancy.evidence")
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO reconciliation_discrepancies (
                        id, run_id, tenant_id, type, description,
                        related_payment_id, related_request_id, evidence, status
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, 'OPEN')
                    """,
                    (
                        discrepancy_id,
                        run_id,
                        tenant_id,
                        disc_type,
                        description,
                        related_payment_id,
                        related_request_id,
                        json.dumps(evidence, default=_json_default),
                    ),
                )
                cur.execute(
                    """
                    INSERT INTO audit_events (
                        tenant_id, actor_type, actor_id, action,
                        resource_type, resource_id, details
                    )
                    VALUES (%s, %s, %s, 'reconciliation.discrepancy_detected', 'DISCREPANCY', %s, %s::jsonb)
                    """,
                    (tenant_id, actor_type, actor_id, discrepancy_id, json.dumps({"type": disc_type})),
                )

    @_map_pg_errors
    def list_payment_requests_with_verification(
        self,
        tenant_id: str,
        *,
        cursor: str | None = None,
        limit: int = 100,
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Consulta read-only con JOIN a payment_verifications y paginación por cursor `id`."""
        if not tenant_id or not tenant_id.strip():
            raise ValueError("tenant_id requerido")
        safe_limit = max(1, min(int(limit), 500))
        clauses = ["pr.tenant_id = %s"]
        params: list[Any] = [tenant_id.strip()]
        if cursor and cursor.strip():
            clauses.append("pr.id < %s")
            params.append(cursor.strip())
        params.append(safe_limit + 1)
        sql = (
            "SELECT pr.id, pr.tenant_id, pr.network, pr.symbol, pr.asset_id, "
            "pr.amount, pr.internal_reference, pr.end_to_end_id, pr.status, "
            "pr.created_at, pv.tx_hash AS verified_tx_hash, "
            "pv.delivered_amount AS verified_delivered_amount "
            "FROM payment_requests pr "
            "LEFT JOIN payment_verifications pv "
            "  ON pv.tenant_id = pr.tenant_id "
            " AND pv.payment_request_id = pr.id "
            " AND pv.verification_status = 'VERIFIED' "
            f"WHERE {' AND '.join(clauses)} "
            "ORDER BY pr.id DESC LIMIT %s"
        )
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, tuple(params))
                rows = list(cur.fetchall())
        next_cursor = None
        if len(rows) > safe_limit:
            rows = rows[:safe_limit]
            next_cursor = rows[-1]["id"]
        return rows, next_cursor

    @_map_pg_errors
    def list_runs(self, tenant_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT run_id, tenant_id, checked_payments, checked_requests, created_at
                    FROM reconciliation_runs
                    WHERE tenant_id = %s
                    ORDER BY created_at DESC
                    LIMIT %s
                    """,
                    (tenant_id, max(1, min(limit, 500))),
                )
                return list(cur.fetchall())

    @_map_pg_errors
    def list_discrepancies(
        self,
        tenant_id: str,
        *,
        status: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses = ["tenant_id = %s"]
        params: list[Any] = [tenant_id]
        if status:
            clauses.append("status = %s")
            params.append(status)
        params.append(max(1, min(limit, 500)))
        sql = (
            "SELECT id, run_id, tenant_id, type, description, "
            "related_payment_id, related_request_id, evidence, status, created_at "
            f"FROM reconciliation_discrepancies WHERE {' AND '.join(clauses)} "
            "ORDER BY created_at DESC LIMIT %s"
        )
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, tuple(params))
                return list(cur.fetchall())

    @_map_pg_errors
    def update_discrepancy_status(
        self,
        *,
        tenant_id: str,
        discrepancy_id: str,
        new_status: str,
        actor_type: str = "USER",
        actor_id: str = "system",
    ) -> bool:
        if new_status not in ("OPEN", "UNDER_REVIEW", "RESOLVED", "REJECTED"):
            raise ValueError(f"Estado de discrepancia inválido: {new_status}")
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE reconciliation_discrepancies
                    SET status = %s
                    WHERE tenant_id = %s AND id = %s
                    RETURNING id
                    """,
                    (new_status, tenant_id, discrepancy_id),
                )
                if cur.fetchone() is None:
                    return False
                cur.execute(
                    """
                    INSERT INTO audit_events (
                        tenant_id, actor_type, actor_id, action,
                        resource_type, resource_id, details
                    )
                    VALUES (%s, %s, %s, 'reconciliation.status_updated', 'DISCREPANCY', %s, %s::jsonb)
                    """,
                    (tenant_id, actor_type, actor_id, discrepancy_id, json.dumps({"new_status": new_status})),
                )
                return True


class PostgresReportStore(_BasePostgresStore):
    @_map_pg_errors
    def save_report_metadata(self, metadata: dict[str, Any]) -> None:
        _reject_float(metadata, "report_metadata")
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO report_metadata (
                        id, tenant_id, category, period_start, period_end, format, total_records
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (id) DO NOTHING
                    """,
                    (
                        metadata["id"],
                        metadata.get("tenant_id"),
                        metadata["category"],
                        metadata["period_start"],
                        metadata["period_end"],
                        metadata["format"],
                        metadata["total_records"],
                    ),
                )

    @_map_pg_errors
    def list_reports(
        self,
        tenant_id: str,
        *,
        category: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        clauses = ["tenant_id = %s"]
        params: list[Any] = [tenant_id]
        if category:
            clauses.append("category = %s")
            params.append(category)
        params.append(max(1, min(limit, 500)))
        sql = (
            "SELECT id, tenant_id, category, period_start, period_end, "
            "format, total_records, created_at, retain_until "
            f"FROM report_metadata WHERE {' AND '.join(clauses)} "
            "ORDER BY created_at DESC LIMIT %s"
        )
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, tuple(params))
                return list(cur.fetchall())

    @_map_pg_errors
    def get_report_metadata(
        self, tenant_id: str, report_id: str
    ) -> dict[str, Any] | None:
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, tenant_id, category, period_start, period_end,
                           format, total_records, created_at, retain_until
                    FROM report_metadata
                    WHERE tenant_id = %s AND id = %s
                    """,
                    (tenant_id, report_id),
                )
                return cur.fetchone()
