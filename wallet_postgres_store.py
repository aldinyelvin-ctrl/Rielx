"""Store PostgreSQL opcional para desafíos anti-replay y sesiones de wallet no custodiales."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any

import psycopg
from psycopg.rows import dict_row

from db_pool import validate_pool_requirement
from wallet_connection_layer import WalletChallenge, WalletSession


class PostgresWalletStore:
    """Persiste `wallet_challenges` y `wallet_sessions` con aislamiento por `tenant_id`."""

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

    def save_challenge(self, challenge: WalletChallenge) -> None:
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO wallet_challenges (
                        challenge_id, nonce, tenant_id, address, network, message, expires_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        challenge.challenge_id,
                        challenge.nonce,
                        challenge.tenant_id,
                        challenge.address,
                        challenge.network,
                        challenge.message,
                        challenge.expires_at,
                    ),
                )

    def consume_challenge(
        self,
        *,
        challenge_id: str,
        tenant_id: str,
        address: str,
        network: str,
    ) -> WalletChallenge | None:
        """Consume atómicamente un desafío vigente (un solo uso, anti-replay)."""
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE wallet_challenges
                    SET used_at = NOW()
                    WHERE challenge_id = %s
                      AND tenant_id = %s
                      AND address = %s
                      AND network = %s
                      AND used_at IS NULL
                      AND expires_at > NOW()
                    RETURNING challenge_id, nonce, tenant_id, address,
                              network, message, expires_at
                    """,
                    (challenge_id, tenant_id, address, network.strip().upper()),
                )
                row = cur.fetchone()
                if row is None:
                    return None
                return WalletChallenge(
                    challenge_id=row["challenge_id"],
                    nonce=row["nonce"],
                    tenant_id=row["tenant_id"],
                    address=row["address"],
                    network=row["network"],
                    message=row["message"],
                    expires_at=row["expires_at"],
                )

    def save_session(self, session: WalletSession) -> None:
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO wallet_sessions (
                        session_id, tenant_id, provider, address, network, created_at, revoked_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        session.session_id,
                        session.tenant_id,
                        session.provider,
                        session.address,
                        session.network,
                        session.created_at,
                        session.revoked_at,
                    ),
                )

    def get_active_session(
        self,
        session_id: str,
        *,
        tenant_id: str,
        address: str,
        network: str,
    ) -> WalletSession | None:
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT session_id, tenant_id, provider, address,
                           network, created_at, revoked_at
                    FROM wallet_sessions
                    WHERE session_id = %s
                      AND tenant_id = %s
                      AND address = %s
                      AND network = %s
                      AND revoked_at IS NULL
                    """,
                    (session_id, tenant_id, address, network.strip().upper()),
                )
                row = cur.fetchone()
                if row is None:
                    return None
                return WalletSession(
                    session_id=row["session_id"],
                    tenant_id=row["tenant_id"],
                    provider=row["provider"],
                    address=row["address"],
                    network=row["network"],
                    created_at=row["created_at"],
                    revoked_at=row["revoked_at"],
                )

    def revoke_session(self, session_id: str, *, tenant_id: str) -> bool:
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE wallet_sessions
                    SET revoked_at = NOW()
                    WHERE session_id = %s
                      AND tenant_id = %s
                      AND revoked_at IS NULL
                    RETURNING session_id
                    """,
                    (session_id, tenant_id),
                )
                return cur.fetchone() is not None
