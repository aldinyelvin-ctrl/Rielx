"""Contratos y adaptador PostgreSQL para Enterprise V1 (payment_requests e idempotency_keys)."""

from __future__ import annotations

import json
import uuid
from contextlib import contextmanager
from decimal import Decimal
from typing import Any, Protocol, runtime_checkable

import psycopg
from psycopg.rows import dict_row

from db_pool import validate_pool_requirement
from storage_contract import StorageConflictError, StorageIntegrityError


def _json_default(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return str(obj)
    raise TypeError(f"Tipo no serializable: {type(obj).__name__}")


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
        actor_type: str = "API_KEY",
        actor_id: str = "system",
        req_id: str | None = None,
    ) -> None:
        ...

    def get_payment_request(
        self, tenant_id: str, id_or_e2e: str
    ) -> dict[str, Any] | None:
        ...

    def list_payment_requests(
        self,
        tenant_id: str,
        *,
        status: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        ...

    def mark_payment_verified(
        self,
        *,
        tenant_id: str,
        end_to_end_id: str,
        tx_hash: str,
        delivered_amount: str,
        evidence: dict[str, Any],
        outbox_payload: dict[str, Any],
        subscribed_endpoint_ids: list[str] | tuple[str, ...] = (),
        actor_type: str = "API_KEY",
        actor_id: str = "system",
        req_id: str | None = None,
    ) -> dict[str, Any]:
        ...


class PostgresEnterpriseStore:
    """Persistencia durable V1 sobre PostgreSQL compatible con 002/004/005."""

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
        actor_type: str = "API_KEY",
        actor_id: str = "system",
        req_id: str | None = None,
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
                        json.dumps(response_body, default=_json_default),
                    ),
                )
                cur.execute(
                    """
                    INSERT INTO audit_events (
                        tenant_id, actor_type, actor_id, action,
                        resource_type, resource_id, request_id, details
                    )
                    VALUES (%s, %s, %s, 'payment_request.created', 'PAYMENT_REQUEST', %s, %s, %s::jsonb)
                    """,
                    (
                        tenant_id,
                        actor_type,
                        actor_id,
                        payment_request["id"],
                        req_id,
                        json.dumps(
                            {
                                "end_to_end_id": payment_request["end_to_end_id"],
                                "network": payment_request["network"],
                                "asset_id": payment_request["asset_id"],
                                "amount": str(payment_request["amount"]),
                            },
                            default=_json_default,
                        ),
                    ),
                )

    def get_payment_request(
        self, tenant_id: str, id_or_e2e: str
    ) -> dict[str, Any] | None:
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, tenant_id, network, symbol, asset_id, amount,
                           internal_reference, commercial_reference, end_to_end_id,
                           return_url, status, expires_at, created_at
                    FROM payment_requests
                    WHERE tenant_id = %s AND (end_to_end_id = %s OR id = %s)
                    """,
                    (tenant_id, id_or_e2e, id_or_e2e),
                )
                return cur.fetchone()

    def list_payment_requests(
        self,
        tenant_id: str,
        *,
        status: str | None = None,
        date_from: str | None = None,
        date_to: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        if not tenant_id or not tenant_id.strip():
            raise ValueError("tenant_id requerido")
        clauses = ["tenant_id = %s"]
        params: list[Any] = [tenant_id.strip()]
        if status:
            clauses.append("status = %s")
            params.append(status)
        if date_from:
            clauses.append("created_at::date >= %s::date")
            params.append(date_from)
        if date_to:
            clauses.append("created_at::date <= %s::date")
            params.append(date_to)
        params.append(max(1, min(limit, 500)))
        sql = (
            "SELECT id, tenant_id, network, symbol, asset_id, amount, "
            "internal_reference, commercial_reference, end_to_end_id, "
            "return_url, status, expires_at, created_at "
            f"FROM payment_requests WHERE {' AND '.join(clauses)} "
            "ORDER BY created_at DESC LIMIT %s"
        )
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, tuple(params))
                return list(cur.fetchall())

    def mark_payment_verified(
        self,
        *,
        tenant_id: str,
        end_to_end_id: str,
        tx_hash: str,
        delivered_amount: str,
        evidence: dict[str, Any],
        outbox_payload: dict[str, Any],
        subscribed_endpoint_ids: list[str] | tuple[str, ...] = (),
        actor_type: str = "API_KEY",
        actor_id: str = "system",
        req_id: str | None = None,
    ) -> dict[str, Any]:
        """Transacción atómica v3: bloqueo FOR UPDATE, append-only verification, outbox y auditoría."""
        with self._connection() as conn:
            with conn.cursor() as cur:
                # 1. Bloqueo por fila con aislamiento de tenant
                cur.execute(
                    """
                    SELECT id, status, network, asset_id, amount
                    FROM payment_requests
                    WHERE tenant_id = %s AND end_to_end_id = %s
                    FOR UPDATE
                    """,
                    (tenant_id, end_to_end_id),
                )
                req = cur.fetchone()
                if req is None:
                    return {"outcome": "NOT_FOUND"}

                request_id = req["id"]
                status = req["status"]

                # 2. Matriz de transiciones
                if status in ("VERIFIED", "CONFIRMED"):
                    cur.execute(
                        """
                        SELECT tx_hash
                        FROM payment_verifications
                        WHERE tenant_id = %s
                          AND payment_request_id = %s
                          AND verification_status = 'VERIFIED'
                        LIMIT 1
                        """,
                        (tenant_id, request_id),
                    )
                    existing_ver = cur.fetchone()
                    if existing_ver and existing_ver["tx_hash"] == tx_hash:
                        return {"outcome": "IDEMPOTENT_OK", "payment_request_id": request_id}
                    raise StorageConflictError("ALREADY_VERIFIED_WITH_OTHER_TX")

                if status in ("EXPIRED", "CANCELLED"):
                    raise StorageConflictError("REQUEST_NOT_PAYABLE")

                if status not in ("PENDING", "PENDING_VERIFICATION", "VERIFICATION_REVIEW"):
                    raise StorageConflictError("INVALID_STATE_TRANSITION")

                # 3. Historial append-only en payment_verifications
                verification_id = f"ver_{uuid.uuid4().hex[:16]}"
                try:
                    cur.execute(
                        """
                        INSERT INTO payment_verifications (
                            id, tenant_id, payment_request_id, network, asset_id,
                            tx_hash, verification_status, delivered_amount,
                            verification_evidence, verified_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, 'VERIFIED', %s, %s::jsonb, NOW())
                        """,
                        (
                            verification_id,
                            tenant_id,
                            request_id,
                            req["network"],
                            req["asset_id"],
                            tx_hash,
                            str(delivered_amount),
                            json.dumps(evidence, default=_json_default),
                        ),
                    )
                except psycopg.errors.UniqueViolation as exc:
                    raise StorageConflictError("TX_HASH_ALREADY_USED") from exc

                # 4. Actualizar estado de solicitud
                cur.execute(
                    """
                    UPDATE payment_requests
                    SET status = 'VERIFIED'
                    WHERE tenant_id = %s AND id = %s
                    """,
                    (tenant_id, request_id),
                )

                # 5. Outbox lógico único: recuperar event_id real y validar payload en conflicto
                candidate_event_id = f"evt_{uuid.uuid4().hex[:16]}"
                serialized_payload = json.dumps(outbox_payload, sort_keys=True, default=_json_default)
                cur.execute(
                    """
                    INSERT INTO outbox_events (
                        event_id, tenant_id, aggregate_type, aggregate_id,
                        event_type, payload
                    )
                    VALUES (%s, %s, 'PAYMENT_REQUEST', %s, 'payment.verified', %s::jsonb)
                    ON CONFLICT (tenant_id, aggregate_type, aggregate_id, event_type) DO NOTHING
                    RETURNING event_id, payload
                    """,
                    (candidate_event_id, tenant_id, request_id, serialized_payload),
                )
                outbox_row = cur.fetchone()
                if outbox_row is not None:
                    event_id = outbox_row["event_id"]
                else:
                    cur.execute(
                        """
                        SELECT event_id, payload
                        FROM outbox_events
                        WHERE tenant_id = %s
                          AND aggregate_type = 'PAYMENT_REQUEST'
                          AND aggregate_id = %s
                          AND event_type = 'payment.verified'
                        """,
                        (tenant_id, request_id),
                    )
                    existing_outbox = cur.fetchone()
                    if existing_outbox is None:
                        raise StorageIntegrityError("OUTBOX_EVENT_MISSING")
                    if existing_outbox["payload"] != outbox_payload:
                        raise StorageIntegrityError("OUTBOX_PAYLOAD_MISMATCH")
                    event_id = existing_outbox["event_id"]

                # 6. Encolar una fila de entrega por endpoint suscrito
                for ep_id in subscribed_endpoint_ids:
                    cur.execute(
                        """
                        INSERT INTO webhook_deliveries (
                            delivery_id, event_id, endpoint_id, tenant_id,
                            event_type, payload, attempt, status, next_attempt_at
                        )
                        VALUES (%s, %s, %s, %s, 'payment.verified', %s::jsonb, 0, 'PENDING', NOW())
                        ON CONFLICT (event_id, endpoint_id) DO NOTHING
                        """,
                        (
                            f"whd_{uuid.uuid4().hex[:16]}",
                            event_id,
                            ep_id,
                            tenant_id,
                            serialized_payload,
                        ),
                    )

                # 7. Auditoría global append-only en la misma transacción
                cur.execute(
                    """
                    INSERT INTO audit_events (
                        tenant_id, actor_type, actor_id, action,
                        resource_type, resource_id, request_id, details
                    )
                    VALUES (%s, %s, %s, 'payment.verified', 'PAYMENT_REQUEST', %s, %s, %s::jsonb)
                    """,
                    (
                        tenant_id,
                        actor_type,
                        actor_id,
                        request_id,
                        req_id,
                        json.dumps(
                            {
                                "verification_id": verification_id,
                                "event_id": event_id,
                                "tx_hash": tx_hash,
                                "delivered_amount": str(delivered_amount),
                            },
                            default=_json_default,
                        ),
                    ),
                )

                return {
                    "outcome": "VERIFIED",
                    "payment_request_id": request_id,
                    "verification_id": verification_id,
                    "event_id": event_id,
                }
