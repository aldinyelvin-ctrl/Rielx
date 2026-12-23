"""Almacén anti-replay durable en PostgreSQL para autenticación HMAC v2."""

from __future__ import annotations

import hashlib
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any

import psycopg
from psycopg.rows import dict_row

from db_pool import validate_pool_requirement


def hash_replay_key(replay_key: str) -> str:
    """Deriva el hash SHA-256 hex de `replay_key` (no guarda firma ni nonce en claro)."""
    if not isinstance(replay_key, str) or not replay_key:
        raise ValueError("replay_key debe ser una cadena no vacía")
    return hashlib.sha256(replay_key.encode("utf-8")).hexdigest()


class PostgresReplayCache:
    """Implementación PostgreSQL de `ReplayCacheProtocol` compartida entre workers."""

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

    def check_and_store(
        self,
        replay_key: str,
        *,
        ttl_seconds: int,
        now_seconds: int,
    ) -> bool:
        """Inserta o renueva una clave expirada en un solo round-trip atómico.

        Retorna True si la clave es nueva o ya había expirado (aceptar),
        False si ya existe y sigue vigente (replay).
        """
        key_hash = hash_replay_key(replay_key)
        now_dt = datetime.fromtimestamp(int(now_seconds), tz=timezone.utc)
        expires_dt = datetime.fromtimestamp(
            int(now_seconds) + max(1, int(ttl_seconds)), tz=timezone.utc
        )
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO hmac_replay_cache (key_hash, expires_at)
                    VALUES (%s, %s)
                    ON CONFLICT (key_hash) DO UPDATE
                        SET expires_at = EXCLUDED.expires_at,
                            created_at = NOW()
                        WHERE hmac_replay_cache.expires_at <= %s
                    RETURNING key_hash
                    """,
                    (key_hash, expires_dt, now_dt),
                )
                return cur.fetchone() is not None

    def purge_expired(
        self,
        *,
        now_seconds: int | None = None,
        limit: int = 1000,
    ) -> int:
        """Elimina registros vencidos en lotes acotados sin bloquear el path crítico."""
        ts = int(time.time()) if now_seconds is None else int(now_seconds)
        now_dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        safe_limit = max(1, min(int(limit), 10000))
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    DELETE FROM hmac_replay_cache
                    WHERE ctid IN (
                        SELECT ctid
                        FROM hmac_replay_cache
                        WHERE expires_at <= %s
                        LIMIT %s
                    )
                    """,
                    (now_dt, safe_limit),
                )
                return int(cur.rowcount or 0)
