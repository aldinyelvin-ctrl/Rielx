"""Pruebas PR 7: secret_crypto.py (envelope/versionado, validación estricta y legacy/NULL)."""

from __future__ import annotations

import base64
import hashlib
import hmac

import pytest

from secret_crypto import (
    AES_256_KEY_BYTES,
    SecretCryptoError,
    SecretKeyRing,
    decode_aes256_key,
    resolve_secret,
)


class _DeterministicAEADFake:
    """Fake AEAD autenticado solo para pruebas unitarias (sin sustituir AESGCM en prod)."""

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


def test_decode_aes256_key_strict_validation():
    valid_key = b"k" * AES_256_KEY_BYTES
    b64 = base64.b64encode(valid_key).decode("ascii")
    assert decode_aes256_key(b64) == valid_key

    with pytest.raises(SecretCryptoError):
        decode_aes256_key("")
    with pytest.raises(SecretCryptoError):
        decode_aes256_key("not-base64!!!")
    with pytest.raises(SecretCryptoError):
        decode_aes256_key(base64.b64encode(b"short").decode("ascii"))


def test_encrypt_decrypt_version_rotation_and_sanitized_errors():
    k1 = b"1" * AES_256_KEY_BYTES
    k2 = b"2" * AES_256_KEY_BYTES
    backend = _DeterministicAEADFake()

    ring_v1 = SecretKeyRing({"v1": k1}, active_version="v1", kms_key_ref="kms://local-v1", backend=backend)
    enc = ring_v1.encrypt("SUPER_SECRET_VALUE_ABC", aad=b"tenant_a:whe_1")
    assert enc.key_version == "v1"
    assert enc.encryption_alg == "AES-256-GCM"
    assert enc.kms_key_ref == "kms://local-v1"
    assert "SUPER_SECRET_VALUE_ABC" not in enc.ciphertext

    # Rotación v1 -> v2 mantiene lectura de v1
    ring_v2 = SecretKeyRing({"v1": k1, "v2": k2}, active_version="v2", backend=backend)
    assert (
        ring_v2.decrypt(
            ciphertext_b64=enc.ciphertext,
            nonce_b64=enc.nonce,
            key_version=enc.key_version,
            aad=b"tenant_a:whe_1",
        )
        == "SUPER_SECRET_VALUE_ABC"
    )

    # AAD distinto o versión inexistente -> error sanitizado sin filtrar secretos
    with pytest.raises(SecretCryptoError) as exc_aad:
        ring_v2.decrypt(
            ciphertext_b64=enc.ciphertext,
            nonce_b64=enc.nonce,
            key_version="v1",
            aad=b"tenant_b:whe_1",
        )
    assert "SUPER_SECRET_VALUE_ABC" not in str(exc_aad.value)

    with pytest.raises(SecretCryptoError, match="no disponible"):
        ring_v2.decrypt(
            ciphertext_b64=enc.ciphertext,
            nonce_b64=enc.nonce,
            key_version="v99",
        )


def test_resolve_secret_legacy_and_null_key_version_compatibility():
    k1 = b"3" * AES_256_KEY_BYTES
    ring = SecretKeyRing({"v1": k1}, active_version="v1", backend=_DeterministicAEADFake())
    enc = ring.encrypt("ENC_VALUE_XYZ")

    # AES-256-GCM con key_version=None cae a active_version
    assert (
        resolve_secret(
            keyring=ring,
            ciphertext=enc.ciphertext,
            nonce=enc.nonce,
            key_version=None,
            encryption_alg="AES-256-GCM",
        )
        == "ENC_VALUE_XYZ"
    )

    # LEGACY_PLAIN permitido solo si allow_legacy_plain=True
    assert (
        resolve_secret(
            keyring=ring,
            legacy_plain="OLD_PLAIN_SECRET",
            encryption_alg="LEGACY_PLAIN",
            allow_legacy_plain=True,
        )
        == "OLD_PLAIN_SECRET"
    )
    with pytest.raises(SecretCryptoError):
        resolve_secret(
            keyring=ring,
            legacy_plain="OLD_PLAIN_SECRET",
            encryption_alg="LEGACY_PLAIN",
            allow_legacy_plain=False,
        )

    # Algoritmo inválido o KMS_ENVELOPE local rechazados
    with pytest.raises(SecretCryptoError):
        resolve_secret(keyring=ring, legacy_plain="x", encryption_alg="XOR")
    with pytest.raises(SecretCryptoError):
        resolve_secret(keyring=ring, ciphertext="x", encryption_alg="KMS_ENVELOPE")
