"""Cifrado reversible AES-256-GCM con versionado de llaves y compatibilidad legacy/NULL."""

from __future__ import annotations

import base64
import binascii
import os
import secrets
from dataclasses import dataclass
from typing import Any, Mapping, Protocol, runtime_checkable

VALID_ENCRYPTION_ALGS: frozenset[str] = frozenset(
    {"LEGACY_PLAIN", "AES-256-GCM", "KMS_ENVELOPE"}
)
AES_256_KEY_BYTES = 32
GCM_NONCE_BYTES = 12


class SecretCryptoError(ValueError):
    """Error sanitizado de cifrado/descifrado (nunca expone claves ni texto claro)."""


@dataclass(frozen=True)
class EncryptedSecret:
    ciphertext: str
    nonce: str | None
    key_version: str
    encryption_alg: str = "AES-256-GCM"
    kms_key_ref: str | None = None


@runtime_checkable
class AEADBackendProtocol(Protocol):
    def encrypt(self, key: bytes, nonce: bytes, plaintext: bytes, aad: bytes | None) -> bytes:
        ...

    def decrypt(self, key: bytes, nonce: bytes, ciphertext: bytes, aad: bytes | None) -> bytes:
        ...


class _CryptographyAESGCMBackend:
    """Backend AES-256-GCM delegado a `cryptography` (nunca criptografía casera)."""

    def _load_cls(self):
        try:
            from cryptography.hazmat.primitives.ciphers.aead import AESGCM
        except ImportError as exc:
            raise SecretCryptoError(
                "Dependencia 'cryptography' requerida para AES-256-GCM"
            ) from exc
        return AESGCM

    def encrypt(self, key: bytes, nonce: bytes, plaintext: bytes, aad: bytes | None) -> bytes:
        aesgcm = self._load_cls()(key)
        return aesgcm.encrypt(nonce, plaintext, aad)

    def decrypt(self, key: bytes, nonce: bytes, ciphertext: bytes, aad: bytes | None) -> bytes:
        aesgcm = self._load_cls()(key)
        return aesgcm.decrypt(nonce, ciphertext, aad)


def decode_aes256_key(key_b64: str) -> bytes:
    """Valida y decodifica una clave AES-256 (exactamente 32 bytes) en base64 estricto."""
    if not isinstance(key_b64, str) or not key_b64.strip():
        raise SecretCryptoError("Clave de cifrado ausente o inválida")
    try:
        raw = base64.b64decode(key_b64.strip().encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError, ValueError) as exc:
        raise SecretCryptoError("Clave de cifrado base64 inválida") from exc
    if len(raw) != AES_256_KEY_BYTES:
        raise SecretCryptoError(
            f"La clave AES-256 debe medir exactamente {AES_256_KEY_BYTES} bytes"
        )
    return raw


def _validate_version(key_version: str) -> str:
    if not isinstance(key_version, str) or not key_version.strip():
        raise SecretCryptoError("key_version requerido")
    return key_version.strip()


def _validate_alg(encryption_alg: str) -> str:
    if encryption_alg not in VALID_ENCRYPTION_ALGS:
        raise SecretCryptoError(f"encryption_alg no soportado: {encryption_alg}")
    return encryption_alg


class SecretKeyRing:
    """Anillo de llaves versionado para rotación sin corte (`v1` -> `v2`)."""

    def __init__(
        self,
        keys: Mapping[str, bytes],
        *,
        active_version: str,
        kms_key_ref: str | None = None,
        backend: AEADBackendProtocol | None = None,
    ) -> None:
        if not keys:
            raise SecretCryptoError("El keyring requiere al menos una clave")
        clean_keys: dict[str, bytes] = {}
        for ver, raw in keys.items():
            clean_ver = _validate_version(ver)
            if not isinstance(raw, (bytes, bytearray)) or len(raw) != AES_256_KEY_BYTES:
                raise SecretCryptoError(
                    f"Clave inválida para versión '{clean_ver}' (se requieren 32 bytes)"
                )
            clean_keys[clean_ver] = bytes(raw)
        clean_active = _validate_version(active_version)
        if clean_active not in clean_keys:
            raise SecretCryptoError(
                f"active_version '{clean_active}' no existe en el keyring"
            )
        self._keys = clean_keys
        self.active_version = clean_active
        self.kms_key_ref = kms_key_ref.strip() if isinstance(kms_key_ref, str) and kms_key_ref.strip() else None
        self._backend: AEADBackendProtocol = (
            backend if backend is not None else _CryptographyAESGCMBackend()
        )

    @classmethod
    def from_env(
        cls,
        *,
        env_var: str = "RIELX_ENCRYPTION_KEY_B64",
        version_var: str = "RIELX_ENCRYPTION_KEY_VERSION",
        kms_ref_var: str = "RIELX_KMS_KEY_REF",
        backend: AEADBackendProtocol | None = None,
    ) -> "SecretKeyRing":
        key_b64 = os.environ.get(env_var, "")
        active_version = os.environ.get(version_var, "v1")
        kms_ref = os.environ.get(kms_ref_var) or None
        return cls(
            {active_version: decode_aes256_key(key_b64)},
            active_version=active_version,
            kms_key_ref=kms_ref,
            backend=backend,
        )

    def encrypt(
        self,
        plaintext: str,
        *,
        aad: bytes | None = None,
        encryption_alg: str = "AES-256-GCM",
    ) -> EncryptedSecret:
        alg = _validate_alg(encryption_alg)
        if alg != "AES-256-GCM":
            raise SecretCryptoError(f"encrypt solo soporta AES-256-GCM, no {alg}")
        if not isinstance(plaintext, str) or not plaintext:
            raise SecretCryptoError("Texto a cifrar vacío o inválido")

        key = self._keys[self.active_version]
        nonce = secrets.token_bytes(GCM_NONCE_BYTES)
        try:
            ct = self._backend.encrypt(key, nonce, plaintext.encode("utf-8"), aad)
        except SecretCryptoError:
            raise
        except Exception as exc:
            raise SecretCryptoError("Error al cifrar secreto") from exc

        return EncryptedSecret(
            ciphertext=base64.b64encode(ct).decode("ascii"),
            nonce=base64.b64encode(nonce).decode("ascii"),
            key_version=self.active_version,
            encryption_alg="AES-256-GCM",
            kms_key_ref=self.kms_key_ref,
        )

    def decrypt(
        self,
        *,
        ciphertext_b64: str,
        nonce_b64: str | None,
        key_version: str | None,
        encryption_alg: str = "AES-256-GCM",
        aad: bytes | None = None,
    ) -> str:
        alg = _validate_alg(encryption_alg)
        if alg != "AES-256-GCM":
            raise SecretCryptoError(f"decrypt requiere AES-256-GCM, no {alg}")
        ver = _validate_version(key_version or self.active_version)
        key = self._keys.get(ver)
        if key is None:
            raise SecretCryptoError(f"Versión de llave no disponible: {ver}")
        if not isinstance(nonce_b64, str) or not nonce_b64.strip():
            raise SecretCryptoError("Nonce ausente para AES-256-GCM")
        try:
            nonce = base64.b64decode(nonce_b64.strip().encode("ascii"), validate=True)
            ct = base64.b64decode(ciphertext_b64.strip().encode("ascii"), validate=True)
        except (binascii.Error, UnicodeEncodeError, ValueError, AttributeError) as exc:
            raise SecretCryptoError("Ciphertext o nonce base64 inválido") from exc
        if len(nonce) != GCM_NONCE_BYTES:
            raise SecretCryptoError(
                f"Nonce AES-256-GCM inválido (se requieren {GCM_NONCE_BYTES} bytes)"
            )
        try:
            pt = self._backend.decrypt(key, nonce, ct, aad)
            return pt.decode("utf-8")
        except SecretCryptoError:
            raise
        except Exception as exc:
            raise SecretCryptoError("No fue posible descifrar el secreto") from exc


def resolve_secret(
    *,
    keyring: SecretKeyRing | None,
    legacy_plain: str | None = None,
    ciphertext: str | None = None,
    nonce: str | None = None,
    key_version: str | None = None,
    encryption_alg: str | None = None,
    aad: bytes | None = None,
    allow_legacy_plain: bool = True,
) -> str:
    """Compatibilidad dual-read (`AES-256-GCM`, `LEGACY_PLAIN` y `key_version=NULL`)."""
    alg = (encryption_alg or "LEGACY_PLAIN").strip()
    _validate_alg(alg)

    if alg == "AES-256-GCM":
        if keyring is None:
            raise SecretCryptoError("SecretKeyRing requerido para descifrar AES-256-GCM")
        if not ciphertext:
            raise SecretCryptoError("Ciphertext ausente para AES-256-GCM")
        return keyring.decrypt(
            ciphertext_b64=ciphertext,
            nonce_b64=nonce,
            key_version=key_version or keyring.active_version,
            encryption_alg=alg,
            aad=aad,
        )

    if alg == "KMS_ENVELOPE":
        raise SecretCryptoError("Descifrado KMS_ENVELOPE no configurado en modo local")

    if not allow_legacy_plain:
        raise SecretCryptoError("Secretos LEGACY_PLAIN deshabilitados")
    if not isinstance(legacy_plain, str) or not legacy_plain:
        raise SecretCryptoError("Secreto legacy ausente")
    return legacy_plain
