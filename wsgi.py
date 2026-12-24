"""Entrypoint WSGI listo para Gunicorn/Waitress con /healthz, /readyz y cierre limpio."""

from __future__ import annotations

import atexit
import os
from typing import Any

from flask import Flask, jsonify

from db_pool import create_connection_pool
from dev_server import create_dev_app


def _check_database(pool: Any | None) -> tuple[bool, str]:
    if pool is None:
        return True, "in_memory"
    try:
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1 AS ok")
                row = cur.fetchone()
                if row is None:
                    return False, "db_error"
                cur.execute(
                    "SELECT COUNT(*) AS cnt FROM schema_migrations WHERE version IN ("
                    "'004_tenants_api_keys_and_verifications', "
                    "'005_outbox_and_global_audit', "
                    "'006_panel_users_and_sessions', "
                    "'007_replay_cache'"
                    ")"
                )
                mig_row = cur.fetchone()
                cnt = int(mig_row["cnt"] if isinstance(mig_row, dict) else mig_row[0])
                if cnt < 4:
                    return False, "migrations_incomplete"
        return True, "ok"
    except Exception:
        return False, "db_unavailable"


def _check_crypto_config(env: str) -> tuple[bool, str]:
    # Sin leer ni exponer valores secretos: solo comprueba presencia cuando aplica.
    if env in ("sandbox", "production"):
        if os.environ.get("RIELX_ENCRYPTION_KEY_B64", "").strip() or os.environ.get(
            "RIELX_KMS_KEY_REF", ""
        ).strip():
            return True, "configured"
        return True, "not_configured_legacy"
    return True, "dev_mode"


def build_wsgi_app(
    *,
    env: str | None = None,
    pool: Any | None = None,
    dsn: str | None = None,
    register_atexit: bool = True,
) -> tuple[Flask, Any | None]:
    """Construye la app WSGI y expone `/healthz` y `/readyz` sin filtrar secretos."""
    resolved_env = (
        env if env is not None else os.environ.get("RIELX_ENV", "development")
    ).strip().lower()
    resolved_dsn = (
        dsn if dsn is not None else os.environ.get("RIELX_DEV_DATABASE_URL", "")
    ).strip()

    owned_pool = None
    active_pool = pool
    if active_pool is None and resolved_dsn:
        owned_pool = create_connection_pool(resolved_dsn)
        active_pool = owned_pool
    elif active_pool is None and resolved_env in ("sandbox", "production"):
        raise RuntimeError(
            f"RIELX_DEV_DATABASE_URL es obligatorio para iniciar wsgi en '{resolved_env}'"
        )

    app = create_dev_app(env=resolved_env, pool=active_pool)

    if owned_pool is not None and register_atexit:
        atexit.register(owned_pool.close)

    @app.get("/healthz")
    def healthz():
        # Liveness puro: sin consultar DB ni RPC.
        return jsonify({"status": "ok"}), 200

    @app.get("/readyz")
    def readyz():
        db_ok, db_status = _check_database(active_pool)
        crypto_ok, crypto_status = _check_crypto_config(resolved_env)
        ready = db_ok and crypto_ok
        return (
            jsonify(
                {
                    "status": "ready" if ready else "not_ready",
                    "env": resolved_env,
                    "checks": {
                        "database": db_status,
                        "crypto": crypto_status,
                    },
                }
            ),
            200 if ready else 503,
        )

    return app, owned_pool


def get_application() -> Flask:
    """Fábrica lazy para Gunicorn/Waitress (`wsgi:get_application()`)."""
    app, _ = build_wsgi_app()
    return app


# Export estándar solo cuando se importa como módulo WSGI directo con RIELX_WSGI_AUTOSTART=1
application: Flask | None = (
    get_application()
    if os.environ.get("RIELX_WSGI_AUTOSTART", "0").strip() in ("1", "true", "yes")
    else None
)
