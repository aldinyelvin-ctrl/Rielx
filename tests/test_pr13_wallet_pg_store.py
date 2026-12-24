"""Pruebas PR 13 (wallet PG store): migración 009 idempotente y PostgresWalletStore."""

from __future__ import annotations

import os
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from wallet_connection_layer import WalletChallenge, WalletSession
from wallet_postgres_store import PostgresWalletStore


class _FakeCursor:
    def __init__(self, state: dict[str, Any]) -> None:
        self._state = state
        self._row: dict[str, Any] | None = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql: str, params: tuple[Any, ...] = ()):
        if "INSERT INTO wallet_challenges" in sql:
            cid, nonce, tid, addr, net, msg, exp = params
            assert nonce not in {c["nonce"] for c in self._state["challenges"].values()}
            self._state["challenges"][cid] = {
                "challenge_id": cid,
                "nonce": nonce,
                "tenant_id": tid,
                "address": addr,
                "network": net,
                "message": msg,
                "expires_at": exp,
                "used_at": None,
            }
            self._row = None
        elif "UPDATE wallet_challenges" in sql:
            cid, tid, addr, net = params
            ch = self._state["challenges"].get(cid)
            now = datetime.now(timezone.utc)
            if (
                ch
                and ch["tenant_id"] == tid
                and ch["address"] == addr
                and ch["network"] == net
                and ch["used_at"] is None
                and ch["expires_at"] > now
            ):
                ch["used_at"] = now
                self._row = dict(ch)
            else:
                self._row = None
        elif "INSERT INTO wallet_sessions" in sql:
            sid, tid, prov, addr, net, created, revoked = params
            self._state["sessions"][sid] = {
                "session_id": sid,
                "tenant_id": tid,
                "provider": prov,
                "address": addr,
                "network": net,
                "created_at": created,
                "revoked_at": revoked,
            }
            self._row = None
        elif "SELECT session_id" in sql:
            sid, tid, addr, net = params
            s = self._state["sessions"].get(sid)
            if (
                s
                and s["tenant_id"] == tid
                and s["address"] == addr
                and s["network"] == net
                and s["revoked_at"] is None
            ):
                self._row = dict(s)
            else:
                self._row = None
        elif "UPDATE wallet_sessions" in sql:
            sid, tid = params
            s = self._state["sessions"].get(sid)
            if s and s["tenant_id"] == tid and s["revoked_at"] is None:
                s["revoked_at"] = datetime.now(timezone.utc)
                self._row = {"session_id": sid}
            else:
                self._row = None

    def fetchone(self):
        return self._row


class _FakeConn:
    def __init__(self, state):
        self._state = state

    def cursor(self):
        return _FakeCursor(self._state)

    def commit(self):
        return None

    def rollback(self):
        return None


class _FakePool:
    def __init__(self):
        self.state = {"challenges": {}, "sessions": {}}

    @contextmanager
    def connection(self):
        yield _FakeConn(self.state)


def test_migration_009_sql_contract():
    sql = (
        Path(__file__).resolve().parent.parent
        / "migrations"
        / "009_wallet_challenges_and_sessions.sql"
    ).read_text(encoding="utf-8")
    assert "CREATE TABLE IF NOT EXISTS wallet_challenges" in sql
    assert "nonce TEXT NOT NULL UNIQUE" in sql
    assert "CREATE TABLE IF NOT EXISTS wallet_sessions" in sql
    assert "009_wallet_challenges_and_sessions" in sql
    code_sql = "\n".join(
        line for line in sql.splitlines() if not line.lstrip().startswith("--")
    ).lower()
    assert "private_key" not in code_sql
    assert "seed" not in code_sql


def test_postgres_wallet_store_anti_replay_and_tenant_isolation():
    store = PostgresWalletStore(pool=_FakePool(), env="sandbox")
    now = datetime.now(timezone.utc)
    ch = WalletChallenge(
        challenge_id="wch_1",
        nonce="nonce_unique_1",
        tenant_id="tenant_a",
        address="rAddrA",
        network="XRPL",
        message="RIELX_AUTH|tenant_a|XRPL|rAddrA|nonce_unique_1",
        expires_at=now + timedelta(seconds=120),
    )
    store.save_challenge(ch)

    # Cross-tenant rechazado
    assert (
        store.consume_challenge(
            challenge_id="wch_1",
            tenant_id="tenant_b",
            address="rAddrA",
            network="XRPL",
        )
        is None
    )

    # Primer consumo válido, segundo rechazado (anti-replay)
    assert (
        store.consume_challenge(
            challenge_id="wch_1",
            tenant_id="tenant_a",
            address="rAddrA",
            network="XRPL",
        )
        is not None
    )
    assert (
        store.consume_challenge(
            challenge_id="wch_1",
            tenant_id="tenant_a",
            address="rAddrA",
            network="XRPL",
        )
        is None
    )

    sess = WalletSession(
        session_id="ws_1",
        tenant_id="tenant_a",
        provider="xrpl-testnet-wallet",
        address="rAddrA",
        network="XRPL",
        created_at=now,
    )
    store.save_session(sess)
    assert store.get_active_session("ws_1", tenant_id="tenant_a", address="rAddrA", network="XRPL") is not None
    assert store.get_active_session("ws_1", tenant_id="tenant_b", address="rAddrA", network="XRPL") is None
    assert store.revoke_session("ws_1", tenant_id="tenant_b") is False
    assert store.revoke_session("ws_1", tenant_id="tenant_a") is True
    assert store.get_active_session("ws_1", tenant_id="tenant_a", address="rAddrA", network="XRPL") is None


@pytest.mark.skipif(
    not os.environ.get("RIELX_DEV_DATABASE_URL"),
    reason="RIELX_DEV_DATABASE_URL no configurado en esta sesión",
)
def test_live_postgres_migration_009_idempotent():
    from db_pool import create_connection_pool
    from tenant_auth_store import PostgresTenantAuthStore

    dsn = os.environ["RIELX_DEV_DATABASE_URL"]
    mig_sql = (
        Path(__file__).resolve().parent.parent
        / "migrations"
        / "009_wallet_challenges_and_sessions.sql"
    ).read_text(encoding="utf-8")
    pool = create_connection_pool(dsn, min_size=1, max_size=2)
    try:
        with pool.connection() as conn:
            conn.execute(mig_sql)
            conn.execute(mig_sql)
            conn.commit()
        tid = f"t_w_{uuid.uuid4().hex[:8]}"
        PostgresTenantAuthStore(pool=pool, env="development").create_tenant(
            tenant_id=tid, name="Wallet Live", environment="development"
        )
        store = PostgresWalletStore(pool=pool, env="development")
        ch = WalletChallenge(
            challenge_id=f"wch_{uuid.uuid4().hex[:8]}",
            nonce=uuid.uuid4().hex,
            tenant_id=tid,
            address="rAddrLive",
            network="XRPL",
            message="msg",
            expires_at=datetime.now(timezone.utc) + timedelta(seconds=60),
        )
        store.save_challenge(ch)
        assert store.consume_challenge(
            challenge_id=ch.challenge_id, tenant_id=tid, address="rAddrLive", network="XRPL"
        ) is not None
        assert store.consume_challenge(
            challenge_id=ch.challenge_id, tenant_id=tid, address="rAddrLive", network="XRPL"
        ) is None
    finally:
        pool.close()
