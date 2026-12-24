"""Pruebas PR 11: contrato de capa de conexión de wallets no custodial (con fakes locales).

NOTA: `wallet_connection_layer.py` aún no existe en el repositorio; este archivo
valida el contrato objetivo usando mocks/fakes locales estrictamente en memoria.
"""

from __future__ import annotations

import hmac
import hashlib
import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import pytest


@dataclass
class _WalletChallenge:
    nonce: str
    address: str
    network: str
    expires_at: datetime
    used: bool = False


@dataclass
class _WalletSession:
    session_id: str
    tenant_id: str
    address: str
    network: str
    revoked: bool = False


class _FakeWalletLayer:
    """Fake local del contrato objetivo de conexión de wallets (sin claves privadas ni seeds)."""

    def __init__(self, now_fn):
        self._now = now_fn
        self._challenges: dict[str, _WalletChallenge] = {}
        self._sessions: dict[str, _WalletSession] = {}

    def issue_challenge(self, *, address: str, network: str, ttl_seconds: int = 120) -> _WalletChallenge:
        nonce = secrets.token_hex(16)
        ch = _WalletChallenge(
            nonce=nonce,
            address=address,
            network=network,
            expires_at=self._now() + timedelta(seconds=ttl_seconds),
        )
        self._challenges[nonce] = ch
        return ch

    def verify_and_connect(
        self,
        *,
        tenant_id: str,
        nonce: str,
        address: str,
        network: str,
        signature: str,
        verifier,
    ) -> _WalletSession:
        ch = self._challenges.get(nonce)
        if ch is None:
            raise PermissionError("CHALLENGE_NOT_FOUND")
        if ch.used:
            raise PermissionError("CHALLENGE_REPLAYED")
        if ch.expires_at <= self._now():
            raise PermissionError("CHALLENGE_EXPIRED")
        if ch.address != address or ch.network != network:
            raise PermissionError("CONTEXT_MISMATCH")
        if not verifier(ch.nonce, address, network, signature):
            raise PermissionError("INVALID_SIGNATURE")
        ch.used = True
        sess = _WalletSession(
            session_id=f"ws_{secrets.token_hex(8)}",
            tenant_id=tenant_id,
            address=address,
            network=network,
        )
        self._sessions[sess.session_id] = sess
        return sess

    def revoke(self, session_id: str, *, tenant_id: str) -> bool:
        s = self._sessions.get(session_id)
        if s is None or s.tenant_id != tenant_id or s.revoked:
            return False
        s.revoked = True
        return True

    def is_active(self, session_id: str, *, address: str, network: str) -> bool:
        s = self._sessions.get(session_id)
        if s is None or s.revoked:
            return False
        # Cambio de cuenta o red invalida la sesión
        return s.address == address and s.network == network


def _fake_sign(nonce: str, address: str, network: str, secret_key: str) -> str:
    msg = f"{network}:{address}:{nonce}".encode("utf-8")
    return hmac.new(secret_key.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def _fake_verify(expected_key: str):
    def _v(nonce: str, address: str, network: str, sig: str) -> bool:
        return hmac.compare_digest(_fake_sign(nonce, address, network, expected_key), sig)

    return _v


def test_wallet_challenge_expiration_anti_replay_and_account_network_change():
    now = [datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)]
    layer = _FakeWalletLayer(lambda: now[0])

    ch = layer.issue_challenge(address="rAddr1", network="XRPL", ttl_seconds=60)
    sig = _fake_sign(ch.nonce, "rAddr1", "XRPL", "test_signer_key")

    sess = layer.verify_and_connect(
        tenant_id="tenant_a",
        nonce=ch.nonce,
        address="rAddr1",
        network="XRPL",
        signature=sig,
        verifier=_fake_verify("test_signer_key"),
    )
    assert layer.is_active(sess.session_id, address="rAddr1", network="XRPL") is True

    # Ninguna estructura guarda claves privadas ni seeds
    assert "seed" not in str(sess).lower()
    assert "private" not in str(sess).lower()

    # Anti-replay: el mismo desafío no puede reutilizarse
    with pytest.raises(PermissionError, match="CHALLENGE_REPLAYED"):
        layer.verify_and_connect(
            tenant_id="tenant_a",
            nonce=ch.nonce,
            address="rAddr1",
            network="XRPL",
            signature=sig,
            verifier=_fake_verify("test_signer_key"),
        )

    # Cambio de cuenta o red invalida la sesión activa
    assert layer.is_active(sess.session_id, address="rAddr2", network="XRPL") is False
    assert layer.is_active(sess.session_id, address="rAddr1", network="STELLAR") is False

    # Revocación aislada por tenant
    assert layer.revoke(sess.session_id, tenant_id="tenant_b") is False
    assert layer.revoke(sess.session_id, tenant_id="tenant_a") is True
    assert layer.is_active(sess.session_id, address="rAddr1", network="XRPL") is False

    # Expiración de desafío
    ch_exp = layer.issue_challenge(address="rAddr1", network="XRPL", ttl_seconds=10)
    now[0] = now[0] + timedelta(seconds=11)
    with pytest.raises(PermissionError, match="CHALLENGE_EXPIRED"):
        layer.verify_and_connect(
            tenant_id="tenant_a",
            nonce=ch_exp.nonce,
            address="rAddr1",
            network="XRPL",
            signature=_fake_sign(ch_exp.nonce, "rAddr1", "XRPL", "test_signer_key"),
            verifier=_fake_verify("test_signer_key"),
        )
