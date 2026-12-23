"""Autenticación API Key + HMAC, roles y formato de error estándar para Rielx V1."""

from __future__ import annotations

import hashlib
import hmac
import time
import uuid
from dataclasses import dataclass
from typing import Any, Literal

from flask import jsonify

Role = Literal["OWNER", "ADMIN", "FINANCE", "DEVELOPER", "VIEWER"]
VALID_ROLES: frozenset[str] = frozenset(
    {"OWNER", "ADMIN", "FINANCE", "DEVELOPER", "VIEWER"}
)

DEFAULT_REPLAY_WINDOW_SECONDS = 300


@dataclass(frozen=True)
class ApiKeyRecord:
    key_id: str
    secret: str
    role: Role
    tenant_id: str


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


def compute_hmac_signature(
    secret: str,
    timestamp: str,
    method: str,
    path: str,
    body: bytes,
) -> str:
    body_hash = hashlib.sha256(body).hexdigest()
    canonical = f"{timestamp}\n{method.upper()}\n{path}\n{body_hash}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), canonical, hashlib.sha256).hexdigest()


def verify_hmac_request(
    *,
    key_record: ApiKeyRecord | None,
    timestamp: str | None,
    signature: str | None,
    method: str,
    path: str,
    body: bytes,
    now_seconds: int | None = None,
    replay_window_seconds: int = DEFAULT_REPLAY_WINDOW_SECONDS,
) -> tuple[bool, str]:
    if key_record is None:
        return False, "API key inválida o no registrada"
    if not timestamp or not signature:
        return False, "Faltan cabeceras de autenticación HMAC"
    try:
        ts_int = int(timestamp)
    except ValueError:
        return False, "Timestamp HMAC inválido"

    current_ts = int(time.time()) if now_seconds is None else now_seconds
    if abs(current_ts - ts_int) > replay_window_seconds:
        return False, "Timestamp HMAC fuera de ventana de tolerancia"

    expected = compute_hmac_signature(
        key_record.secret, timestamp, method, path, body
    )
    if not hmac.compare_digest(expected, signature.strip().lower()):
        return False, "Firma HMAC inválida"
    return True, "ok"


def is_role_allowed(role: str, allowed_roles: frozenset[str]) -> bool:
    return role in VALID_ROLES and role in allowed_roles
