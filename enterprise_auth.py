"""Autenticación API Key + HMAC, roles, anti-replay y formato de error estándar para Rielx V1."""

from __future__ import annotations

import hashlib
import hmac
import logging
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Literal, Protocol, runtime_checkable
from urllib.parse import parse_qsl, urlencode

from flask import jsonify, request

logger = logging.getLogger(__name__)

Role = Literal["OWNER", "ADMIN", "FINANCE", "DEVELOPER", "VIEWER"]
VALID_ROLES: frozenset[str] = frozenset(
    {"OWNER", "ADMIN", "FINANCE", "DEVELOPER", "VIEWER"}
)

READ_V1_ROLES: frozenset[str] = frozenset(
    {"OWNER", "ADMIN", "FINANCE", "DEVELOPER", "VIEWER"}
)
CREATE_PAYMENT_REQUEST_ROLES: frozenset[str] = frozenset(
    {"OWNER", "ADMIN", "FINANCE", "DEVELOPER"}
)
WRITE_WEBHOOK_ROLES: frozenset[str] = frozenset(
    {"OWNER", "ADMIN", "DEVELOPER"}
)

DEFAULT_REPLAY_WINDOW_SECONDS = 300
PUBLIC_UNAUTHORIZED_MESSAGE = "Credenciales HMAC inválidas"
PUBLIC_FORBIDDEN_MESSAGE = "Rol no autorizado para esta operación"


@dataclass(frozen=True)
class ApiKeyRecord:
    key_id: str
    secret: str
    role: Role
    tenant_id: str


@runtime_checkable
class ReplayCacheProtocol(Protocol):
    """Contrato para deduplicación anti-replay con TTL (memoria, Redis o PostgreSQL)."""

    def check_and_store(
        self,
        replay_key: str,
        *,
        ttl_seconds: int,
        now_seconds: int,
    ) -> bool:
        """Registra la clave si no existe o expiró.

        Retorna True si es nueva (aceptar), False si ya fue vista (replay).
        """
        ...


class InMemoryReplayCache:
    """Almacén anti-replay en memoria con TTL para desarrollo y pruebas."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, int] = {}

    def check_and_store(
        self,
        replay_key: str,
        *,
        ttl_seconds: int,
        now_seconds: int,
    ) -> bool:
        with self._lock:
            expired = [k for k, exp in self._entries.items() if exp <= now_seconds]
            for k in expired:
                del self._entries[k]

            existing_exp = self._entries.get(replay_key)
            if existing_exp is not None and existing_exp > now_seconds:
                return False

            self._entries[replay_key] = now_seconds + max(1, ttl_seconds)
            return True


def error_response(
    code: str,
    message: str,
    *,
    status_code: int,
    details: dict[str, Any] | None = None,
    request_id: str | None = None,
):
    """Construye una respuesta de error estándar de Rielx Enterprise V1."""
    req_id = request_id or str(uuid.uuid4())
    payload = {
        "success": False,
        "error": {
            "code": code,
            "message": message,
            "details": details if details is not None else {},
            "request_id": req_id,
        },
    }
    return jsonify(payload), status_code


def _canonical_query_string(query_string: str | bytes | None) -> str:
    if not query_string:
        return ""
    raw = (
        query_string.decode("utf-8", errors="surrogateescape")
        if isinstance(query_string, bytes)
        else str(query_string)
    )
    if raw.startswith("?"):
        raw = raw[1:]
    if not raw:
        return ""
    pairs = parse_qsl(raw, keep_blank_values=True)
    pairs.sort()
    return urlencode(pairs, doseq=False)


def _is_canonical_timestamp(timestamp: str | None) -> bool:
    return bool(timestamp) and timestamp.isascii() and timestamp.isdigit()


def compute_hmac_signature(
    secret: str,
    timestamp: str,
    method: str,
    path: str,
    body: bytes,
    *,
    query_string: str | bytes = "",
    nonce: str | None = None,
) -> str:
    body_hash = hashlib.sha256(body).hexdigest()
    canon_qs = _canonical_query_string(query_string)
    target = f"{path}?{canon_qs}" if canon_qs else path
    canonical = f"{timestamp}\n{method.upper()}\n{target}\n{body_hash}"
    if nonce is not None and nonce.strip():
        canonical = f"{canonical}\n{nonce.strip()}"
    return hmac.new(
        secret.encode("utf-8"), canonical.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def verify_hmac_request(
    *,
    key_record: ApiKeyRecord | None,
    timestamp: str | None,
    signature: str | None,
    method: str,
    path: str,
    body: bytes,
    query_string: str | bytes = "",
    nonce: str | None = None,
    require_nonce: bool = False,
    replay_cache: ReplayCacheProtocol | None = None,
    now_seconds: int | None = None,
    replay_window_seconds: int = DEFAULT_REPLAY_WINDOW_SECONDS,
) -> tuple[bool, str]:
    if key_record is None:
        return False, "API key inválida o no registrada"
    if not timestamp or not signature:
        return False, "Faltan cabeceras de autenticación HMAC"
    if not _is_canonical_timestamp(timestamp):
        return False, "Timestamp HMAC inválido"

    clean_nonce = nonce.strip() if isinstance(nonce, str) and nonce.strip() else None
    if require_nonce and clean_nonce is None:
        return False, "Falta cabecera X-Rielx-Nonce obligatoria"

    ts_int = int(timestamp)
    current_ts = int(time.time()) if now_seconds is None else now_seconds
    if abs(current_ts - ts_int) > replay_window_seconds:
        return False, "Timestamp HMAC fuera de ventana de tolerancia"

    sig_clean = signature.strip().lower()
    expected = compute_hmac_signature(
        key_record.secret,
        timestamp,
        method,
        path,
        body,
        query_string=query_string,
        nonce=clean_nonce,
    )
    if not hmac.compare_digest(expected, sig_clean):
        return False, "Firma HMAC inválida"

    if replay_cache is not None:
        replay_key = (
            f"nonce:{key_record.key_id}:{clean_nonce}"
            if clean_nonce is not None
            else f"sig:{key_record.key_id}:{sig_clean}"
        )
        accepted = replay_cache.check_and_store(
            replay_key,
            ttl_seconds=max(1, replay_window_seconds * 2),
            now_seconds=current_ts,
        )
        if not accepted:
            return False, "Replay HMAC detectado dentro de la ventana"

    return True, "ok"


def is_role_allowed(role: str, allowed_roles: frozenset[str]) -> bool:
    return role in VALID_ROLES and role in allowed_roles


def require_v1_auth(
    *,
    key_lookup: Callable[[str], ApiKeyRecord | None],
    allowed_roles: frozenset[str],
    now_seconds: int | None = None,
    replay_cache: ReplayCacheProtocol | None = None,
    replay_window_seconds: int = DEFAULT_REPLAY_WINDOW_SECONDS,
    require_nonce: bool = False,
    request_id: str | None = None,
) -> tuple[ApiKeyRecord | None, Any | None]:
    """Valida autenticación HMAC + anti-replay + rol usando la request Flask actual.

    Retorna `(key_record, None)` si la autorización es válida, o `(None, response)`
    con `401` genérico (sin oráculo de `key_id`) o `403` si el rol no está permitido.
    """
    req_id = request_id or str(uuid.uuid4())
    key_id = request.headers.get("X-Rielx-Key", "").strip()
    timestamp = request.headers.get("X-Rielx-Timestamp")
    signature = request.headers.get("X-Rielx-Signature")
    nonce = request.headers.get("X-Rielx-Nonce")
    raw_body = request.get_data()

    key_record = key_lookup(key_id) if key_id else None
    ok, auth_reason = verify_hmac_request(
        key_record=key_record,
        timestamp=timestamp,
        signature=signature,
        method=request.method,
        path=request.path,
        body=raw_body,
        query_string=request.query_string,
        nonce=nonce,
        require_nonce=require_nonce,
        replay_cache=replay_cache,
        now_seconds=now_seconds,
        replay_window_seconds=replay_window_seconds,
    )
    if not ok or key_record is None:
        logger.warning(
            "Autenticación HMAC rechazada [request_id=%s path=%s]: %s",
            req_id,
            request.path,
            auth_reason,
        )
        return None, error_response(
            "UNAUTHORIZED",
            PUBLIC_UNAUTHORIZED_MESSAGE,
            status_code=401,
            request_id=req_id,
        )

    if not is_role_allowed(key_record.role, allowed_roles):
        logger.warning(
            "Autorización de rol rechazada [request_id=%s tenant=%s path=%s role=%s]",
            req_id,
            key_record.tenant_id,
            request.path,
            key_record.role,
        )
        return None, error_response(
            "FORBIDDEN",
            PUBLIC_FORBIDDEN_MESSAGE,
            status_code=403,
            request_id=req_id,
        )

    return key_record, None
