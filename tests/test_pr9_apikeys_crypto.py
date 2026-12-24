"""Pruebas PR 9: dual-read de api_keys con SecretKeyRing / resolve_secret."""

from __future__ import annotations

import hashlib
import hmac
from contextlib import contextmanager
from typing import Any

import pytest

from enterprise_auth import ApiKeyRecord
from secret_crypto import AES_256_KEY_BYTES, SecretCryptoError, SecretKeyRing
from tenant_auth_store import PostgresTenantAuthStore


class _DeterministicAEADFake:
    def _stream(self, key: bytes, nonce: bytes, length: int) -> bytes:
        out = b""
        counter = 0
        while len(out) < length:
            out += hashlib.sha256(key + nonce + counter.to_bytes(4, "big")).digest()
            counter += 1
        return out[:length]

    def encrypt(self, key: bytes, nonce: bytes, plaintext: bytes, aad: bytes | None) -> bytes:
        ks = self._stream(key, nonce, len(plaintext))
        body = bytes(a ^ b for a, b in zip(plaintext, ks))
        tag = hmac.new(key, nonce + (aad or b"") + body, hashlib.sha256).digest()[:16]
        return body + tag

    def decrypt(self, key: bytes, nonce: bytes, ciphertext: bytes, aad: bytes | None) -> bytes:
        body, tag = ciphertext[:-16], ciphertext[-16:]
        expected = hmac.new(key, nonce + (aad or b"") + body, hashlib.sha256).digest()[:16]
        if not hmac.compare_digest(tag, expected):
            raise ValueError("auth tag mismatch")
        ks = self._stream(key, nonce, len(body))
        return bytes(a ^ b for a, b in zip(body, ks))


class _FakeCursor:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self._row = row

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql: str, params: tuple[Any, ...] = ()):
        return None

    def fetchone(self):
        return self._row


class _FakeConn:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self._row = row

    def cursor(self):
        return _FakeCursor(self._row)

    def commit(self):
        return None

    def rollback(self):
        return None


class _FakePool:
    def __init__(self, row: dict[str, Any] | None) -> None:
        self._row = row

    @contextmanager
    def connection(self):
        yield _FakeConn(self._row)


def test_api_key_record_decrypts_aes256_gcm_and_null_key_version():
    k1 = b"b" * AES_256_KEY_BYTES
    ring = SecretKeyRing({"v1": k1}, active_version="v1", backend=_DeterministicAEADFake())
    enc = ring.encrypt("API_HMAC_SECRET_999")

    row = {
        "key_id": "k_gcm",
        "tenant_id": "tenant_9",
        "key_prefix": "rk_9",
        "secret_ciphertext": enc.ciphertext,
        "secret_nonce": enc.nonce,
        "encryption_alg": "AES-256-GCM",
        "kms_key_ref": None,
        "key_version": None,
        "role": "DEVELOPER",
        "expires_at": None,
    }
    store = PostgresTenantAuthStore(pool=_FakePool(row), env="sandbox", keyring=ring)
    rec = store.get_active_api_key_record("k_gcm")
    assert isinstance(rec, ApiKeyRecord)
    assert rec.secret == "API_HMAC_SECRET_999"
    assert rec.tenant_id == "tenant_9"
    assert rec.role == "DEVELOPER"


def test_api_key_record_legacy_plain_and_sanitized_errors():
    row = {
        "key_id": "k_leg",
        "tenant_id": "tenant_9",
        "key_prefix": "rk_l",
        "secret_ciphertext": "LEGACY_API_SECRET",
        "secret_nonce": None,
        "encryption_alg": "LEGACY_PLAIN",
        "kms_key_ref": None,
        "key_version": "v1",
        "role": "OWNER",
        "expires_at": None,
    }
    s_ok = PostgresTenantAuthStore(pool=_FakePool(row), env="development", allow_legacy_plain=True)
    assert s_ok.get_active_api_key_record("k_leg").secret == "LEGACY_API_SECRET"

    s_blk = PostgresTenantAuthStore(pool=_FakePool(row), env="sandbox", allow_legacy_plain=False)
    with pytest.raises(SecretCryptoError) as exc:
        s_blk.get_active_api_key_record("k_leg")
    assert "LEGACY_API_SECRET" not in str(exc.value)
