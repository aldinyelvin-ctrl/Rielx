"""Autenticación de usuarios humanos y sesiones opacas para /panel/api/* (stdlib, sin HMAC en navegador)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Protocol, runtime_checkable

import psycopg
from flask import request
from psycopg.rows import dict_row

from db_pool import validate_pool_requirement
from enterprise_auth import VALID_ROLES, error_response, is_role_allowed

SESSION_COOKIE_NAME = "rielx_panel_session"
SESSION_MAX_AGE_SECONDS = 28800  # 8 horas
SCRYPT_N = 16384
SCRYPT_R = 8
SCRYPT_P = 1
SCRYPT_DKLEN = 32
PUBLIC_LOGIN_ERROR = "Credenciales inválidas"
PUBLIC_SESSION_ERROR = "Sesión inválida o expirada"
PUBLIC_CSRF_ERROR = "Token CSRF inválido o ausente"
PUBLIC_FORBIDDEN_ERROR = "Rol no autorizado para esta operación"


@dataclass(frozen=True)
class PanelSessionRecord:
    user_id: str
    email: str
    tenant_id: str
    role: str
    csrf_token: str
    expires_at: datetime


def hash_password(password: str) -> str:
    """Genera hash scrypt con salt aleatorio de 16 bytes (stdlib)."""
    if not isinstance(password, str) or not password:
        raise ValueError("La contraseña no puede estar vacía")
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=SCRYPT_N,
        r=SCRYPT_R,
        p=SCRYPT_P,
        dklen=SCRYPT_DKLEN,
    )
    salt_b64 = base64.b64encode(salt).decode("ascii")
    hash_b64 = base64.b64encode(derived).decode("ascii")
    return f"scrypt${SCRYPT_N}${SCRYPT_R}${SCRYPT_P}${salt_b64}${hash_b64}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Verifica una contraseña contra su hash scrypt en tiempo constante."""
    if not isinstance(password, str) or not isinstance(stored_hash, str):
        return False
    parts = stored_hash.split("$")
    if len(parts) != 6 or parts[0] != "scrypt":
        return False
    try:
        n_val = int(parts[1])
        r_val = int(parts[2])
        p_val = int(parts[3])
        salt = base64.b64decode(parts[4].encode("ascii"))
        expected = base64.b64decode(parts[5].encode("ascii"))
    except (ValueError, TypeError):
        return False
    try:
        candidate = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=n_val,
            r=r_val,
            p=p_val,
            dklen=len(expected),
        )
    except ValueError:
        return False
    return hmac.compare_digest(candidate, expected)


def hash_session_token(raw_token: str) -> str:
    """Deriva el hash SHA-256 hex almacenado en DB (nunca guardar token en claro)."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def is_secure_cookie_env(env: str) -> bool:
    return (env or "").strip().lower() in ("sandbox", "production")


def attach_session_cookie(response: Any, raw_token: str, *, env: str) -> None:
    response.set_cookie(
        SESSION_COOKIE_NAME,
        raw_token,
        max_age=SESSION_MAX_AGE_SECONDS,
        httponly=True,
        secure=is_secure_cookie_env(env),
        samesite="Lax",
        path="/",
    )


def clear_session_cookie(response: Any, *, env: str) -> None:
    response.set_cookie(
        SESSION_COOKIE_NAME,
        "",
        max_age=0,
        expires=0,
        httponly=True,
        secure=is_secure_cookie_env(env),
        samesite="Lax",
        path="/",
    )


@runtime_checkable
class PanelAuthStoreProtocol(Protocol):
    def create_user(
        self,
        *,
        tenant_id: str,
        email: str,
        password: str,
        role: str,
        user_id: str | None = None,
        status: str = "ACTIVE",
        actor_id: str = "system",
    ) -> dict[str, Any]:
        ...

    def authenticate_user(self, email: str, password: str) -> dict[str, Any] | None:
        ...

    def create_session(
        self,
        *,
        user_id: str,
        tenant_id: str,
        ttl_seconds: int = SESSION_MAX_AGE_SECONDS,
    ) -> tuple[str, str, datetime]:
        ...

    def get_active_session(self, raw_token: str) -> PanelSessionRecord | None:
        ...

    def revoke_session(
        self,
        raw_token: str,
        *,
        actor_id: str | None = None,
    ) -> bool:
        ...


class InMemoryPanelAuthStore:
    """Almacén en memoria de usuarios y sesiones para development y pruebas unitarias."""

    def __init__(self, clock_utc: Callable[[], datetime] | None = None) -> None:
        self._clock = clock_utc or (lambda: datetime.now(timezone.utc))
        self.users: dict[str, dict[str, Any]] = {}
        self.users_by_email: dict[str, str] = {}
        self.sessions: dict[str, dict[str, Any]] = {}
        self.audit_events: list[dict[str, Any]] = []

    def create_user(
        self,
        *,
        tenant_id: str,
        email: str,
        password: str,
        role: str,
        user_id: str | None = None,
        status: str = "ACTIVE",
        actor_id: str = "system",
    ) -> dict[str, Any]:
        clean_email = email.strip().lower()
        if not clean_email or "@" not in clean_email:
            raise ValueError("Email inválido")
        if role not in VALID_ROLES:
            raise ValueError(f"Rol inválido: {role}")
        if status not in ("ACTIVE", "DISABLED"):
            raise ValueError(f"Estado inválido: {status}")
        if clean_email in self.users_by_email:
            raise ValueError("Email ya registrado")

        uid = user_id or f"usr_{uuid.uuid4().hex[:16]}"
        record = {
            "id": uid,
            "tenant_id": tenant_id,
            "email": clean_email,
            "password_hash": hash_password(password),
            "role": role,
            "status": status,
            "created_at": self._clock(),
            "last_login_at": None,
        }
        self.users[uid] = record
        self.users_by_email[clean_email] = uid
        self.audit_events.append(
            {
                "tenant_id": tenant_id,
                "actor_type": "SYSTEM",
                "actor_id": actor_id,
                "action": "user.created",
                "resource_type": "PANEL_USER",
                "resource_id": uid,
                "details": {"role": role},
            }
        )
        return {
            "id": uid,
            "tenant_id": tenant_id,
            "email": clean_email,
            "role": role,
            "status": status,
        }

    def authenticate_user(self, email: str, password: str) -> dict[str, Any] | None:
        if not isinstance(email, str) or not isinstance(password, str):
            return None
        uid = self.users_by_email.get(email.strip().lower())
        if uid is None:
            # Ejecutar scrypt dummy para reducir diferencia de tiempo.
            verify_password(password, hash_password("dummy_timing_pad"))
            return None
        user = self.users[uid]
        if user["status"] != "ACTIVE":
            verify_password(password, user["password_hash"])
            return None
        if not verify_password(password, user["password_hash"]):
            return None
        user["last_login_at"] = self._clock()
        return {
            "id": user["id"],
            "tenant_id": user["tenant_id"],
            "email": user["email"],
            "role": user["role"],
        }

    def create_session(
        self,
        *,
        user_id: str,
        tenant_id: str,
        ttl_seconds: int = SESSION_MAX_AGE_SECONDS,
    ) -> tuple[str, str, datetime]:
        raw_token = secrets.token_urlsafe(32)
        csrf_token = secrets.token_urlsafe(24)
        token_hash = hash_session_token(raw_token)
        expires_at = self._clock() + timedelta(seconds=max(1, ttl_seconds))
        self.sessions[token_hash] = {
            "token_hash": token_hash,
            "user_id": user_id,
            "tenant_id": tenant_id,
            "csrf_token": csrf_token,
            "expires_at": expires_at,
            "revoked_at": None,
            "created_at": self._clock(),
        }
        self.audit_events.append(
            {
                "tenant_id": tenant_id,
                "actor_type": "USER",
                "actor_id": user_id,
                "action": "user.login",
                "resource_type": "PANEL_SESSION",
                "resource_id": token_hash[:16],
                "details": {},
            }
        )
        return raw_token, csrf_token, expires_at

    def get_active_session(self, raw_token: str) -> PanelSessionRecord | None:
        if not isinstance(raw_token, str) or not raw_token.strip():
            return None
        token_hash = hash_session_token(raw_token.strip())
        sess = self.sessions.get(token_hash)
        if sess is None or sess["revoked_at"] is not None:
            return None
        if sess["expires_at"] <= self._clock():
            return None
        user = self.users.get(sess["user_id"])
        if user is None or user["status"] != "ACTIVE":
            return None
        return PanelSessionRecord(
            user_id=user["id"],
            email=user["email"],
            tenant_id=sess["tenant_id"],
            role=user["role"],
            csrf_token=sess["csrf_token"],
            expires_at=sess["expires_at"],
        )

    def revoke_session(
        self,
        raw_token: str,
        *,
        actor_id: str | None = None,
    ) -> bool:
        if not isinstance(raw_token, str) or not raw_token.strip():
            return False
        token_hash = hash_session_token(raw_token.strip())
        sess = self.sessions.get(token_hash)
        if sess is None or sess["revoked_at"] is not None:
            return False
        sess["revoked_at"] = self._clock()
        self.audit_events.append(
            {
                "tenant_id": sess["tenant_id"],
                "actor_type": "USER",
                "actor_id": actor_id or sess["user_id"],
                "action": "user.logout",
                "resource_type": "PANEL_SESSION",
                "resource_id": token_hash[:16],
                "details": {},
            }
        )
        return True


class PostgresPanelAuthStore:
    """Persistencia durable de usuarios y sesiones del panel en PostgreSQL."""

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

    def create_user(
        self,
        *,
        tenant_id: str,
        email: str,
        password: str,
        role: str,
        user_id: str | None = None,
        status: str = "ACTIVE",
        actor_id: str = "system",
    ) -> dict[str, Any]:
        clean_email = email.strip().lower()
        if not clean_email or "@" not in clean_email:
            raise ValueError("Email inválido")
        if role not in VALID_ROLES:
            raise ValueError(f"Rol inválido: {role}")
        if status not in ("ACTIVE", "DISABLED"):
            raise ValueError(f"Estado inválido: {status}")

        uid = user_id or f"usr_{uuid.uuid4().hex[:16]}"
        pw_hash = hash_password(password)
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO panel_users (id, tenant_id, email, password_hash, role, status)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    RETURNING id, tenant_id, email, role, status, created_at
                    """,
                    (uid, tenant_id, clean_email, pw_hash, role, status),
                )
                row = cur.fetchone()
                cur.execute(
                    """
                    INSERT INTO audit_events (
                        tenant_id, actor_type, actor_id, action,
                        resource_type, resource_id, details
                    )
                    VALUES (%s, 'SYSTEM', %s, 'user.created', 'PANEL_USER', %s, %s::jsonb)
                    """,
                    (tenant_id, actor_id, uid, json.dumps({"role": role})),
                )
                return row

    def authenticate_user(self, email: str, password: str) -> dict[str, Any] | None:
        if not isinstance(email, str) or not isinstance(password, str):
            return None
        clean_email = email.strip().lower()
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT id, tenant_id, email, password_hash, role, status
                    FROM panel_users
                    WHERE LOWER(email) = %s
                    """,
                    (clean_email,),
                )
                row = cur.fetchone()
                if row is None:
                    verify_password(password, hash_password("dummy_timing_pad"))
                    return None
                if row["status"] != "ACTIVE":
                    verify_password(password, row["password_hash"])
                    return None
                if not verify_password(password, row["password_hash"]):
                    return None
                cur.execute(
                    "UPDATE panel_users SET last_login_at = NOW() WHERE id = %s",
                    (row["id"],),
                )
                return {
                    "id": row["id"],
                    "tenant_id": row["tenant_id"],
                    "email": row["email"],
                    "role": row["role"],
                }

    def create_session(
        self,
        *,
        user_id: str,
        tenant_id: str,
        ttl_seconds: int = SESSION_MAX_AGE_SECONDS,
    ) -> tuple[str, str, datetime]:
        raw_token = secrets.token_urlsafe(32)
        csrf_token = secrets.token_urlsafe(24)
        token_hash = hash_session_token(raw_token)
        expires_at = datetime.now(timezone.utc) + timedelta(seconds=max(1, ttl_seconds))
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO panel_sessions (
                        token_hash, user_id, tenant_id, csrf_token, expires_at
                    )
                    VALUES (%s, %s, %s, %s, %s)
                    """,
                    (token_hash, user_id, tenant_id, csrf_token, expires_at),
                )
                cur.execute(
                    """
                    INSERT INTO audit_events (
                        tenant_id, actor_type, actor_id, action,
                        resource_type, resource_id, details
                    )
                    VALUES (%s, 'USER', %s, 'user.login', 'PANEL_SESSION', %s, '{}'::jsonb)
                    """,
                    (tenant_id, user_id, token_hash[:16]),
                )
        return raw_token, csrf_token, expires_at

    def get_active_session(self, raw_token: str) -> PanelSessionRecord | None:
        if not isinstance(raw_token, str) or not raw_token.strip():
            return None
        token_hash = hash_session_token(raw_token.strip())
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT s.user_id, s.tenant_id, s.csrf_token, s.expires_at,
                           u.email, u.role
                    FROM panel_sessions s
                    JOIN panel_users u ON u.id = s.user_id
                    WHERE s.token_hash = %s
                      AND s.revoked_at IS NULL
                      AND s.expires_at > NOW()
                      AND u.status = 'ACTIVE'
                    """,
                    (token_hash,),
                )
                row = cur.fetchone()
                if row is None:
                    return None
                return PanelSessionRecord(
                    user_id=row["user_id"],
                    email=row["email"],
                    tenant_id=row["tenant_id"],
                    role=row["role"],
                    csrf_token=row["csrf_token"],
                    expires_at=row["expires_at"],
                )

    def revoke_session(
        self,
        raw_token: str,
        *,
        actor_id: str | None = None,
    ) -> bool:
        if not isinstance(raw_token, str) or not raw_token.strip():
            return False
        token_hash = hash_session_token(raw_token.strip())
        with self._connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE panel_sessions
                    SET revoked_at = NOW()
                    WHERE token_hash = %s AND revoked_at IS NULL
                    RETURNING tenant_id, user_id
                    """,
                    (token_hash,),
                )
                row = cur.fetchone()
                if row is None:
                    return False
                cur.execute(
                    """
                    INSERT INTO audit_events (
                        tenant_id, actor_type, actor_id, action,
                        resource_type, resource_id, details
                    )
                    VALUES (%s, 'USER', %s, 'user.logout', 'PANEL_SESSION', %s, '{}'::jsonb)
                    """,
                    (row["tenant_id"], actor_id or row["user_id"], token_hash[:16]),
                )
                return True


def require_panel_session(
    *,
    auth_store: PanelAuthStoreProtocol,
    allowed_roles: frozenset[str],
    require_csrf: bool = False,
    request_id: str | None = None,
) -> tuple[PanelSessionRecord | None, Any | None]:
    """Valida cookie HttpOnly de sesión del panel, rol y CSRF opcional para mutaciones."""
    req_id = request_id or str(uuid.uuid4())
    raw_token = request.cookies.get(SESSION_COOKIE_NAME, "")
    if not raw_token:
        return None, error_response(
            "UNAUTHORIZED",
            PUBLIC_SESSION_ERROR,
            status_code=401,
            request_id=req_id,
        )

    session = auth_store.get_active_session(raw_token)
    if session is None:
        return None, error_response(
            "UNAUTHORIZED",
            PUBLIC_SESSION_ERROR,
            status_code=401,
            request_id=req_id,
        )

    if require_csrf:
        provided_csrf = request.headers.get("X-CSRF-Token", "").strip()
        if not provided_csrf or not hmac.compare_digest(provided_csrf, session.csrf_token):
            return None, error_response(
                "CSRF_INVALID",
                PUBLIC_CSRF_ERROR,
                status_code=403,
                request_id=req_id,
            )

    if not is_role_allowed(session.role, allowed_roles):
        return None, error_response(
            "FORBIDDEN",
            PUBLIC_FORBIDDEN_ERROR,
            status_code=403,
            request_id=req_id,
        )

    return session, None
