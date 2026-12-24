"""Pruebas PR 14 (manager PG): WalletConnectionManager con store opcional, purga y CI 009."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from wallet_connection_layer import WalletConnectionManager, WalletLayerError, WalletStoreProtocol
from xrpl_wallet_adapter import XRPLWalletAdapter


class _FakeWalletStore:
    def __init__(self, now_fn):
        self._now = now_fn
        self.challenges = {}
        self.sessions = {}
        self.purged_calls = 0

    def save_challenge(self, challenge):
        self.challenges[challenge.challenge_id] = [challenge, False]

    def consume_challenge(self, *, challenge_id: str, tenant_id: str, address: str, network: str):
        entry = self.challenges.get(challenge_id)
        if entry is None:
            return None
        ch, used = entry
        if used or ch.expires_at <= self._now():
            return None
        if ch.tenant_id != tenant_id or ch.address != address or ch.network != network:
            return None
        entry[1] = True
        return ch

    def save_session(self, session):
        self.sessions[session.session_id] = session

    def get_active_session(self, session_id: str, *, tenant_id: str, address: str, network: str):
        s = self.sessions.get(session_id)
        if s is None or s.revoked_at is not None:
            return None
        if s.tenant_id != tenant_id or s.address != address or s.network != network:
            return None
        return s

    def revoke_session(self, session_id: str, *, tenant_id: str) -> bool:
        s = self.sessions.get(session_id)
        if s is None or s.tenant_id != tenant_id or s.revoked_at is not None:
            return False
        self.sessions[session_id] = type(s)(
            session_id=s.session_id,
            tenant_id=s.tenant_id,
            provider=s.provider,
            address=s.address,
            network=s.network,
            created_at=s.created_at,
            revoked_at=self._now(),
        )
        return True

    def purge_expired_challenges(self, *, now_utc=None) -> int:
        self.purged_calls += 1
        ref = now_utc or self._now()
        exp = [cid for cid, (ch, _) in self.challenges.items() if ch.expires_at <= ref]
        for cid in exp:
            del self.challenges[cid]
        return len(exp)


def test_wallet_manager_with_store_atomic_anti_replay_and_purge():
    now = [datetime(2026, 12, 24, 15, 0, 0, tzinfo=timezone.utc)]
    store = _FakeWalletStore(lambda: now[0])
    assert isinstance(store, WalletStoreProtocol)

    adapter = XRPLWalletAdapter(env="sandbox", signature_verifier=lambda _a, _m, sig: sig == "sig_ok")
    mgr = WalletConnectionManager(adapters={"XRPL": adapter}, store=store, clock_utc=lambda: now[0])

    addr = "rPT1Sjq2YGrBMTttX4GZHjKu9dyfzbpAYe"
    ch = mgr.issue_challenge(tenant_id="t1", address=addr, network="XRPL", ttl_seconds=60)
    sess = mgr.verify_and_connect(
        challenge_id=ch.challenge_id,
        tenant_id="t1",
        address=addr,
        network="XRPL",
        signature="sig_ok",
    )
    assert mgr.get_active_session(sess.session_id, tenant_id="t1", address=addr, network="XRPL") is not None

    # Anti-replay atómico: segundo uso del mismo desafío falla
    with pytest.raises(WalletLayerError, match="Desafío"):
        mgr.verify_and_connect(
            challenge_id=ch.challenge_id,
            tenant_id="t1",
            address=addr,
            network="XRPL",
            signature="sig_ok",
        )

    # Revocación
    assert mgr.revoke_session(sess.session_id, tenant_id="t1") is True
    assert mgr.get_active_session(sess.session_id, tenant_id="t1", address=addr, network="XRPL") is None

    # Purga de desafíos expirados
    mgr.issue_challenge(tenant_id="t1", address=addr, network="XRPL", ttl_seconds=10)
    now[0] = now[0] + timedelta(seconds=120)
    assert mgr.purge_expired_challenges() == 2
    assert store.purged_calls == 1


def test_ci_includes_migration_009():
    ci_yml = (Path(__file__).resolve().parent.parent / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "009_wallet_challenges_and_sessions.sql" in ci_yml
