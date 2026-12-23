"""Pruebas P0-6: ReplayCache durable en PostgreSQL (unitarias + concurrencia en vivo)."""

from __future__ import annotations

import hashlib
import os
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from dev_server import create_dev_app
from enterprise_auth import (
    ApiKeyRecord,
    InMemoryReplayCache,
    ReplayCacheProtocol,
    compute_hmac_signature,
)
from replay_cache_store import PostgresReplayCache, hash_replay_key


class _FakeCursor:
    def __init__(self, state: dict[str, Any]) -> None:
        self._state = state
        self._last_row: dict[str, Any] | None = None
        self.rowcount = 0

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql: str, params: tuple[Any, ...] = ()):
        self._state["queries"].append((sql, params))
        if "INSERT INTO hmac_replay_cache" in sql:
            key_hash, expires_dt, now_dt = params
            existing = self._state["rows"].get(key_hash)
            if existing is None or existing <= now_dt:
                self._state["rows"][key_hash] = expires_dt
                self._last_row = {"key_hash": key_hash}
                self.rowcount = 1
            else:
                self._last_row = None
                self.rowcount = 0
        elif "DELETE FROM hmac_replay_cache" in sql:
            now_dt, limit = params
            expired = [k for k, exp in self._state["rows"].items() if exp <= now_dt][:limit]
            for k in expired:
                del self._state["rows"][k]
            self.rowcount = len(expired)
            self._last_row = None

    def fetchone(self):
        return self._last_row


class _FakeConn:
    def __init__(self, state: dict[str, Any]) -> None:
        self._state = state

    def cursor(self):
        return _FakeCursor(self._state)

    def commit(self):
        return None

    def rollback(self):
        return None


class _FakePool:
    def __init__(self) -> None:
        self.state: dict[str, Any] = {"rows": {}, "queries": []}

    @contextmanager
    def connection(self):
        yield _FakeConn(self.state)


def test_postgres_replay_cache_protocol_and_sha256_hashing():
    pool = _FakePool()
    cache = PostgresReplayCache(pool=pool, env="sandbox")
    assert isinstance(cache, ReplayCacheProtocol)

    raw_key = "nonce:key_123:super_secret_nonce_value"
    expected_hash = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
    assert hash_replay_key(raw_key) == expected_hash
    assert expected_hash != raw_key

    assert cache.check_and_store(raw_key, ttl_seconds=600, now_seconds=1000) is True
    assert cache.check_and_store(raw_key, ttl_seconds=600, now_seconds=1001) is False
    assert cache.check_and_store(raw_key, ttl_seconds=600, now_seconds=1600) is True

    # Nunca almacena el nonce ni la firma en claro
    assert raw_key not in pool.state["rows"]
    assert expected_hash in pool.state["rows"]

    with pytest.raises(ValueError):
        hash_replay_key("")


def test_postgres_replay_cache_requires_pool_in_sandbox_and_production():
    with pytest.raises(RuntimeError, match="ConnectionPool obligatorio"):
        PostgresReplayCache(dsn="postgresql://u:p@localhost/db", env="sandbox")

    with pytest.raises(RuntimeError, match="ConnectionPool obligatorio"):
        PostgresReplayCache(dsn="postgresql://u:p@localhost/db", env="production")


def test_dev_app_uses_injected_replay_cache_and_in_memory_fallback():
    key = ApiKeyRecord("k_rc", "sec_rc_123456", "OWNER", "tenant_rc")
    keys = {key.key_id: key}

    # Sin pool -> InMemoryReplayCache fallback sigue bloqueando replay
    app_mem = create_dev_app(env="development", key_lookup=keys.get)
    c_mem = app_mem.test_client()
    ts = str(int(time.time()))
    nonce = f"n_{uuid.uuid4().hex}"
    sig = compute_hmac_signature(key.secret, ts, "GET", "/v1/payment-requests", b"", nonce=nonce)
    headers = {
        "X-Rielx-Key": key.key_id,
        "X-Rielx-Timestamp": ts,
        "X-Rielx-Nonce": nonce,
        "X-Rielx-Signature": sig,
    }
    assert c_mem.get("/v1/payment-requests", headers=headers).status_code == 200
    assert c_mem.get("/v1/payment-requests", headers=headers).status_code == 401

    # Con replay_cache inyectado -> respeta la instancia provista
    custom_cache = InMemoryReplayCache()
    app_custom = create_dev_app(
        env="development",
        key_lookup=keys.get,
        replay_cache=custom_cache,
    )
    c_custom = app_custom.test_client()
    assert c_custom.get("/v1/payment-requests", headers=headers).status_code == 200
    assert c_custom.get("/v1/payment-requests", headers=headers).status_code == 401

    # Con pool -> instancia PostgresReplayCache automáticamente
    fake_pool = _FakePool()
    app_pg = create_dev_app(env="development", key_lookup=keys.get, pool=fake_pool)
    assert app_pg is not None


@pytest.mark.skipif(
    not os.environ.get("RIELX_DEV_DATABASE_URL"),
    reason="RIELX_DEV_DATABASE_URL no configurado en esta sesión",
)
def test_live_postgres_replay_cache_concurrency_purge_and_two_workers():
    from db_pool import create_connection_pool
    from tenant_auth_store import PostgresTenantAuthStore

    dsn = os.environ["RIELX_DEV_DATABASE_URL"]
    mig_sql = (
        Path(__file__).resolve().parent.parent
        / "migrations"
        / "007_replay_cache.sql"
    ).read_text(encoding="utf-8")

    pool = create_connection_pool(dsn, min_size=2, max_size=10)
    try:
        # 1. Idempotencia de migrations/007_replay_cache.sql
        with pool.connection() as conn:
            conn.execute(mig_sql)
            conn.execute(mig_sql)
            conn.commit()

        cache = PostgresReplayCache(pool=pool, env="development")
        base_ts = int(time.time())
        raw_key = f"nonce:k_live:{uuid.uuid4().hex}"
        expected_hash = hash_replay_key(raw_key)

        # 2. Acepta primera vez, rechaza segunda, acepta tras expirar
        assert cache.check_and_store(raw_key, ttl_seconds=60, now_seconds=base_ts) is True
        assert cache.check_and_store(raw_key, ttl_seconds=60, now_seconds=base_ts + 10) is False
        assert cache.check_and_store(raw_key, ttl_seconds=60, now_seconds=base_ts + 61) is True

        # 3. DB almacena SHA-256 hex y nunca la clave en claro
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT key_hash FROM hmac_replay_cache WHERE key_hash = %s",
                    (expected_hash,),
                )
                assert cur.fetchone() is not None
                cur.execute(
                    "SELECT key_hash FROM hmac_replay_cache WHERE key_hash = %s",
                    (raw_key,),
                )
                assert cur.fetchone() is None

        # 4. Carrera concurrente con 8 hilos: exactamente 1 True y 7 False
        race_key = f"nonce:k_race:{uuid.uuid4().hex}"
        barrier = threading.Barrier(8)
        results: list[bool] = []
        lock = threading.Lock()

        def _worker():
            barrier.wait()
            ok = cache.check_and_store(race_key, ttl_seconds=600, now_seconds=base_ts)
            with lock:
                results.append(ok)

        threads = [threading.Thread(target=_worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert len(results) == 8
        assert results.count(True) == 1
        assert results.count(False) == 7

        # 5. purge_expired borra solo expirados y preserva vigentes
        exp_key = f"nonce:k_exp:{uuid.uuid4().hex}"
        keep_key = f"nonce:k_keep:{uuid.uuid4().hex}"
        assert cache.check_and_store(exp_key, ttl_seconds=10, now_seconds=base_ts - 100) is True
        assert cache.check_and_store(keep_key, ttl_seconds=600, now_seconds=base_ts) is True
        purged = cache.purge_expired(now_seconds=base_ts, limit=1000)
        assert purged >= 1
        assert cache.check_and_store(keep_key, ttl_seconds=600, now_seconds=base_ts) is False

        # 6. Prueba HTTP end-to-end con 2 instancias distintas de create_dev_app(pool=pool)
        tenant_id = f"t_p06_{uuid.uuid4().hex[:8]}"
        t_store = PostgresTenantAuthStore(pool=pool, env="development")
        t_store.create_tenant(tenant_id=tenant_id, name="P06 Live", environment="development")
        key = ApiKeyRecord(f"k_p06_{uuid.uuid4().hex[:8]}", f"sec_{uuid.uuid4().hex}", "OWNER", tenant_id)
        keys = {key.key_id: key}

        app_a = create_dev_app(env="development", pool=pool, key_lookup=keys.get)
        app_b = create_dev_app(env="development", pool=pool, key_lookup=keys.get)
        client_a = app_a.test_client()
        client_b = app_b.test_client()

        ts_str = str(int(time.time()))
        nonce = f"n_shared_{uuid.uuid4().hex}"
        sig = compute_hmac_signature(
            key.secret, ts_str, "GET", "/v1/payment-requests", b"", nonce=nonce
        )
        headers = {
            "X-Rielx-Key": key.key_id,
            "X-Rielx-Timestamp": ts_str,
            "X-Rielx-Nonce": nonce,
            "X-Rielx-Signature": sig,
        }
        assert client_a.get("/v1/payment-requests", headers=headers).status_code == 200
        assert client_b.get("/v1/payment-requests", headers=headers).status_code == 401
    finally:
        pool.close()
