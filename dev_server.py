"""Servidor local de integración entre Panel Empresarial y API Enterprise V1.

Solo para entornos locales `development` o `sandbox`.
- Aplica CORS restringido únicamente a orígenes locales (nunca `*`).
- Sirve los archivos estáticos de `panel_empresarial/` sin exponer secretos.
- Expone los endpoints de solo lectura / estado vacío de Fase 6 alineados con openapi_v1.json.
"""

from __future__ import annotations

import os
import secrets
from pathlib import Path
from typing import Callable

from flask import Flask, jsonify, request, send_from_directory

from enterprise_auth import ApiKeyRecord, error_response
from enterprise_v1_api import InMemoryEnterpriseStore, create_enterprise_v1_app

PANEL_DIR = Path(__file__).resolve().parent / "panel_empresarial"

ALLOWED_LOCAL_ORIGINS: frozenset[str] = frozenset(
    {
        "http://127.0.0.1:8080",
        "http://localhost:8080",
        "http://127.0.0.1:5000",
        "http://localhost:5000",
    }
)

ALLOWED_METHODS = "GET, POST, OPTIONS"
ALLOWED_HEADERS = (
    "Content-Type, Idempotency-Key, X-Rielx-Key, "
    "X-Rielx-Timestamp, X-Rielx-Signature"
)


def _apply_local_cors(app: Flask, allowed_origins: frozenset[str]) -> None:
    @app.before_request
    def _handle_preflight():
        if request.method == "OPTIONS":
            origin = request.headers.get("Origin", "")
            resp = app.make_default_options_response()
            if origin in allowed_origins:
                resp.headers["Access-Control-Allow-Origin"] = origin
                resp.headers["Vary"] = "Origin"
                resp.headers["Access-Control-Allow-Methods"] = ALLOWED_METHODS
                resp.headers["Access-Control-Allow-Headers"] = ALLOWED_HEADERS
            return resp
        return None

    @app.after_request
    def _attach_cors_headers(response):
        origin = request.headers.get("Origin", "")
        if origin in allowed_origins:
            response.headers["Access-Control-Allow-Origin"] = origin
            response.headers["Vary"] = "Origin"
            response.headers["Access-Control-Allow-Methods"] = ALLOWED_METHODS
            response.headers["Access-Control-Allow-Headers"] = ALLOWED_HEADERS
        return response


def create_dev_app(
    *,
    env: str | None = None,
    key_lookup: Callable[[str], ApiKeyRecord | None] | None = None,
    allowed_origins: frozenset[str] = ALLOWED_LOCAL_ORIGINS,
) -> Flask:
    """Crea la app local de integración Panel <-> Enterprise V1."""
    resolved_env = (
        env if env is not None else os.environ.get("RIELX_ENV", "development")
    ).strip().lower()
    if resolved_env not in ("development", "sandbox"):
        raise ValueError(
            f"dev_server.py solo está permitido en development o sandbox, no en {resolved_env}"
        )

    store = InMemoryEnterpriseStore()

    if key_lookup is None:
        # Clave efímera generada en memoria solo para la sesión local.
        ephemeral_key_id = os.environ.get("RIELX_LOCAL_API_KEY") or "dev_local_key"
        ephemeral_secret = (
            os.environ.get("RIELX_LOCAL_HMAC_SECRET") or secrets.token_hex(32)
        )
        local_keys = {
            ephemeral_key_id: ApiKeyRecord(
                key_id=ephemeral_key_id,
                secret=ephemeral_secret,
                role="DEVELOPER",
                tenant_id="tenant_local_dev",
            )
        }
        resolved_lookup = local_keys.get
    else:
        resolved_lookup = key_lookup

    app = create_enterprise_v1_app(key_lookup=resolved_lookup, store=store)
    app.config["RIELX_ENV"] = resolved_env

    _apply_local_cors(app, allowed_origins)

    # --- Archivos estáticos del Panel Empresarial ---
    @app.get("/")
    def serve_panel_index():
        return send_from_directory(PANEL_DIR, "index.html")

    @app.get("/<path:filename>")
    def serve_panel_asset(filename: str):
        if filename.startswith("v1/"):
            return error_response(
                "NOT_FOUND",
                f"Endpoint no encontrado: /{filename}",
                status_code=404,
            )
        target = (PANEL_DIR / filename).resolve()
        if not target.is_file() or PANEL_DIR.resolve() not in target.parents:
            return error_response(
                "NOT_FOUND",
                f"Recurso no encontrado: /{filename}",
                status_code=404,
            )
        return send_from_directory(PANEL_DIR, filename)

    # --- Endpoints locales de lectura alineados con openapi_v1.json ---
    @app.get("/v1/payment-requests")
    def list_payment_requests():
        items = list(store.payment_requests.values())
        return jsonify({"success": True, "data": items}), 200

    @app.get("/v1/webhook-endpoints")
    def list_webhook_endpoints():
        return jsonify({"success": True, "data": []}), 200

    @app.get("/v1/webhook-deliveries")
    def list_webhook_deliveries():
        return jsonify({"success": True, "data": []}), 200

    @app.get("/v1/reconciliation/runs")
    def list_reconciliation_runs():
        return jsonify({"success": True, "data": []}), 200

    @app.get("/v1/reconciliation/discrepancies")
    def list_reconciliation_discrepancies():
        return jsonify({"success": True, "data": []}), 200

    @app.get("/v1/reports")
    def list_reports():
        return jsonify({"success": True, "data": []}), 200

    return app


if __name__ == "__main__":
    dev_env = os.environ.get("RIELX_ENV", "development").strip().lower()
    host = "127.0.0.1"
    port = int(os.environ.get("RIELX_DEV_PORT", "8080"))
    print(f"Rielx dev_server ({dev_env}) escuchando en http://{host}:{port}")
    create_dev_app(env=dev_env).run(host=host, port=port, debug=False)
