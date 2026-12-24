"""Stores PostgreSQL de Tenants/API Keys y Auditoría Global append-only."""

from __future__ import annotations

import json
from contextlib import contextmanager
from decimal import Decimal
from typing import Any

import psycopg
from psycopg.rows import dict_row

from db_pool import validate_pool_requirement
from enterprise_auth import ApiKeyRecord
from secret_crypto import SecretKeyRing, resolve_secret

VALID_ENCRYPTION_ALGS: frozenset[str] = frozenset(
    {"LEGACY_PLAIN", "AES-256-GCM", "KMS_ENVELOPE"}
)


def _json_default(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return str(obj)
    raise TypeError(f"Tipo no serializable: {type(obj).__name__}")


class _PooledStoreBase:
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


class PostgresAuditStore(_PooledStoreBase):
    """Auditoría global estrictamente append-only (solo SELECT e INSERT)."""

    def append_event(
        self,
        *,
        tenant_id: str | None,
        actor_type: str,
        actor_id: str,
        action: str,
        resource_type: str,
        resource_id: str,
        request_id: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO audit_events (
                        tenant_id, actor_type, actor_id, action,
                        resource_type, resource_id, request_id, details
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb)
                    RETURNING id, tenant_id, actor_type, actor_id, action,
                              resource_type, resource_id, request_id, details, created_at
                    """,
                    (
                        tenant_id,
                        actor_type,
                        actor_id,
                        action,
                        resource_type,
                        resource_id,
                        request_id,
                        json.dumps(details or {}, default=_json_default),
                    ),
                )
                return cur.fetchone()

    def list_events(
        self,
        tenant_id: str,
        *,
        action: str | None = None,
        resource_id: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        if not tenant_id or not tenant_id.strip():
            raise ValueError("tenant_id requerido")
        clauses = ["tenant_id = %s"]
        params: list[Any] = [tenant_id.strip()]
        if action:
            clauses.append("action = %s")
            params.append(action)
        if resource_id:
            clauses.append("resource_id = %s")
            params.append(resource_id)
        params.append(max(1, min(limit, 500)))
        sql = (
            "SELECT id, tenant_id, actor_type, actor_id, action, "
            "resource_type, resource_id, request_id, details, created_at "
            f"FROM audit_events WHERE {' AND '.join(clauses)} "
            "ORDER BY id DESC LIMIT %s"
        )
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, tuple(params))
                return list(cur.fetchall())


class PostgresTenantAuthStore(_PooledStoreBase):
    """Persistencia de tenants y api_keys (secret_ciphertext para HMAC-SHA256)."""

    def __init__(
        self,
        dsn: str | None = None,
        *,
        pool: Any | None = None,
        env: str = "development",
        connect_timeout: int = 5,
        keyring: SecretKeyRing | None = None,
        allow_legacy_plain: bool = True,
    ) -> None:
        super().__init__(
            dsn=dsn,
            pool=pool,
            env=env,
            connect_timeout=connect_timeout,
        )
        self._keyring = keyring
        self._allow_legacy_plain = bool(allow_legacy_plain)

    def create_tenant(
        self,
        *,
        tenant_id: str,
        name: str,
        environment: str,
        actor_id: str = "system",
    ) -> dict[str, Any]:
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO tenants (id, name, environment, status)
                    VALUES (%s, %s, %s, 'ACTIVE')
                    RETURNING id, name, environment, status, created_at
                    """,
                    (tenant_id, name, environment),
                )
                row = cur.fetchone()
                cur.execute(
                    """
                    INSERT INTO audit_events (
                        tenant_id, actor_type, actor_id, action,
                        resource_type, resource_id, details
                    )
                    VALUES (%s, 'SYSTEM', %s, 'config.updated', 'TENANT', %s, %s::jsonb)
                    """,
                    (tenant_id, actor_id, tenant_id, json.dumps({"environment": environment})),
                )
                return row

    def create_api_key(
        self,
        *,
        key_id: str,
        tenant_id: str,
        key_prefix: str,
        secret_ciphertext: str,
        role: str,
        key_version: str = "v1",
        secret_nonce: str | None = None,
        encryption_alg: str = "AES-256-GCM",
        kms_key_ref: str | None = None,
        expires_at: str | None = None,
        actor_type: str = "SYSTEM",
        actor_id: str = "system",
    ) -> dict[str, Any]:
        if encryption_alg not in VALID_ENCRYPTION_ALGS:
            raise ValueError(f"encryption_alg inválido: {encryption_alg}")
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO api_keys (
                        key_id, tenant_id, key_prefix, secret_ciphertext,
                        key_version, secret_nonce, encryption_alg, kms_key_ref,
                        role, expires_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING key_id, tenant_id, key_prefix, key_version,
                              role, revoked_at, expires_at, created_at
                    """,
                    (
                        key_id,
                        tenant_id,
                        key_prefix,
                        secret_ciphertext,
                        key_version,
                        secret_nonce,
                        encryption_alg,
                        kms_key_ref,
                        role,
                        expires_at,
                    ),
                )
                row = cur.fetchone()
                cur.execute(
                    """
                    INSERT INTO audit_events (
                        tenant_id, actor_type, actor_id, action,
                        resource_type, resource_id, details
                    )
                    VALUES (%s, %s, %s, 'api_key.created', 'API_KEY', %s, %s::jsonb)
                    """,
                    (
                        tenant_id,
                        actor_type,
                        actor_id,
                        key_id,
                        json.dumps(
                            {
                                "role": role,
                                "key_version": key_version,
                                "encryption_alg": encryption_alg,
                            }
                        ),
                    ),
                )
                return row

    def get_active_api_key(self, key_id: str) -> dict[str, Any] | None:
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT key_id, tenant_id, key_prefix, secret_ciphertext,
                           secret_nonce, encryption_alg, kms_key_ref,
                           key_version, role, expires_at
                    FROM api_keys
                    WHERE key_id = %s
                      AND revoked_at IS NULL
                      AND (expires_at IS NULL OR expires_at > NOW())
                    """,
                    (key_id,),
                )
                return cur.fetchone()

    def get_active_api_key_record(
        self,
        key_id: str,
        *,
        keyring: SecretKeyRing | None = None,
        allow_legacy_plain: bool | None = None,
    ) -> ApiKeyRecord | None:
        """Resuelve un `ApiKeyRecord` interno con dual-read (`AES-256-GCM`, `LEGACY_PLAIN`, `NULL`)."""
        row = self.get_active_api_key(key_id)
        if row is None:
            return None
        effective_ring = keyring if keyring is not None else self._keyring
        effective_allow_legacy = (
            self._allow_legacy_plain
            if allow_legacy_plain is None
            else bool(allow_legacy_plain)
        )
        alg = (row.get("encryption_alg") or "LEGACY_PLAIN").strip()
        secret = resolve_secret(
            keyring=effective_ring,
            legacy_plain=row.get("secret_ciphertext") if alg == "LEGACY_PLAIN" else None,
            ciphertext=row.get("secret_ciphertext"),
            nonce=row.get("secret_nonce"),
            key_version=row.get("secret_key_version") or row.get("key_version"),
            encryption_alg=alg,
            allow_legacy_plain=effective_allow_legacy,
        )
        return ApiKeyRecord(
            key_id=row["key_id"],
            secret=secret,
            role=row["role"],
            tenant_id=row["tenant_id"],
        )

    def revoke_api_key(
        self,
        *,
        tenant_id: str,
        key_id: str,
        actor_type: str = "USER",
        actor_id: str = "system",
    ) -> bool:
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE api_keys
                    SET revoked_at = NOW()
                    WHERE tenant_id = %s AND key_id = %s AND revoked_at IS NULL
                    RETURNING key_id
                    """,
                    (tenant_id, key_id),
                )
                updated = cur.fetchone()
                if updated is None:
                    return False
                cur.execute(
                    """
                    INSERT INTO audit_events (
                        tenant_id, actor_type, actor_id, action,
                        resource_type, resource_id, details
                    )
                    VALUES (%s, %s, %s, 'api_key.revoked', 'API_KEY', %s, '{}'::jsonb)
                    """,
                    (tenant_id, actor_type, actor_id, key_id),
                )
                return True

    def list_api_keys(self, tenant_id: str) -> list[dict[str, Any]]:
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT key_id, tenant_id, key_prefix, key_version,
                           role, revoked_at, expires_at, created_at
                    FROM api_keys
                    WHERE tenant_id = %s
                    ORDER BY created_at DESC
                    """,
                    (tenant_id,),
                )
                return list(cur.fetchall())
