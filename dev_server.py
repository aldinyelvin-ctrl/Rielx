"""Servidor local de integración entre Panel Empresarial y API Enterprise V1.

Solo para entornos locales `development` o `sandbox`.
- Aplica CORS restringido únicamente a orígenes locales (nunca `*`).
- Sirve los archivos estáticos de `panel_empresarial/` sin exponer secretos.
- Expone los endpoints de solo lectura / estado vacío de Fase 6 alineados con openapi_v1.json.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import secrets
import time
import uuid
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from flask import Flask, Response, jsonify, request, send_from_directory

from enterprise_auth import (
    CREATE_PAYMENT_REQUEST_ROLES,
    READ_V1_ROLES,
    WRITE_WEBHOOK_ROLES,
    ApiKeyRecord,
    InMemoryReplayCache,
    ReplayCacheProtocol,
    error_response,
    require_v1_auth,
)
from enterprise_v1_api import (
    InMemoryEnterpriseStore,
    create_enterprise_v1_app,
)

logger = logging.getLogger(__name__)
from blockchain_adapter_contract import BlockchainAdapterProtocol
from ethereum_adapter import EthereumAdapter, EthereumAdapterError
from solana_adapter import SolanaAdapter, SolanaAdapterError
from stellar_adapter import StellarAdapter, StellarAdapterError
from webhooks_engine import (
    WebhookEndpoint,
    create_delivery as create_webhook_delivery,
    sign_webhook_payload,
)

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
    "X-Rielx-Timestamp, X-Rielx-Nonce, X-Rielx-Signature"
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
    adapters: dict[str, BlockchainAdapterProtocol] | None = None,
    webhook_sender: Callable[[str, dict[str, str], bytes], int] | None = None,
    replay_cache: ReplayCacheProtocol | None = None,
    require_nonce: bool | None = None,
) -> Flask:
    """Crea la app local de integración Panel <-> Enterprise V1."""
    resolved_env = (
        env if env is not None else os.environ.get("RIELX_ENV", "development")
    ).strip().lower()
    if resolved_env not in ("development", "sandbox"):
        raise ValueError(
            f"dev_server.py solo está permitido en development o sandbox, no en {resolved_env}"
        )

    resolved_replay_cache = (
        replay_cache if replay_cache is not None else InMemoryReplayCache()
    )
    resolved_require_nonce = (
        (resolved_env in ("sandbox", "production"))
        if require_nonce is None
        else require_nonce
    )

    store = InMemoryEnterpriseStore()
    webhook_endpoints: dict[str, dict] = {}
    webhook_secrets: dict[str, WebhookEndpoint] = {}
    webhook_deliveries: list[dict] = []
    reconciliation_discrepancies: list[dict] = []

    def _dispatch_payment_verified(payment_record: dict) -> None:
        tenant_id = payment_record["tenant_id"]
        now_ts = int(time.time())
        event_payload = {
            "event": "payment.verified",
            "end_to_end_id": payment_record.get("end_to_end_id"),
            "payment_request_id": payment_record.get("id"),
            "network": payment_record.get("network"),
            "asset_id": payment_record.get("asset_id"),
            "delivered_amount": str(
                payment_record["verification"]["delivered_amount"]
            ),
            "tx_hash": payment_record.get("verified_tx_hash"),
            "status": "VERIFIED",
        }
        raw_payload = json.dumps(
            event_payload, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")

        for ep_id, ep_meta in webhook_endpoints.items():
            if ep_meta["tenant_id"] != tenant_id or not ep_meta["enabled"]:
                continue
            if "payment.verified" not in ep_meta["events"]:
                continue
            ep_secret = webhook_secrets[ep_id]
            delivery = create_webhook_delivery(
                endpoint_id=ep_id,
                event_type="payment.verified",
                payload=event_payload,
                now_seconds=now_ts,
            )
            ts_str = str(now_ts)
            sig = sign_webhook_payload(
                ep_secret.active_secret,
                delivery.event_id,
                ts_str,
                raw_payload,
            )
            headers = {
                "Content-Type": "application/json",
                "X-Rielx-Event-Id": delivery.event_id,
                "X-Rielx-Event-Type": "payment.verified",
                "X-Rielx-Webhook-Timestamp": ts_str,
                "X-Rielx-Webhook-Signature": sig,
            }

            http_status: int | None = None
            delivery_status = "PENDING"
            error_detail: str | None = None

            if webhook_sender is not None:
                try:
                    http_status = int(
                        webhook_sender(ep_meta["url"], headers, raw_payload)
                    )
                    if 200 <= http_status < 300:
                        delivery_status = "DELIVERED"
                    else:
                        delivery_status = "RETRYABLE"
                        error_detail = f"HTTP {http_status}"
                except Exception:
                    logger.warning(
                        "Error enviando webhook [endpoint_id=%s event_id=%s]",
                        ep_id,
                        delivery.event_id,
                        exc_info=True,
                    )
                    delivery_status = "RETRYABLE"
                    error_detail = "DELIVERY_ERROR"
            else:
                delivery_status = "RECORDED_LOCAL"

            webhook_deliveries.append(
                {
                    "delivery_id": delivery.delivery_id,
                    "event_id": delivery.event_id,
                    "endpoint_id": ep_id,
                    "tenant_id": tenant_id,
                    "event_type": "payment.verified",
                    "status": delivery_status,
                    "http_status": http_status,
                    "attempt": delivery.attempt,
                    "timestamp": ts_str,
                    "error": error_detail,
                    "payload": event_payload,
                }
            )
    resolved_adapters: dict[str, BlockchainAdapterProtocol] = (
        dict(adapters)
        if adapters is not None
        else {
            "STELLAR": StellarAdapter(env=resolved_env),
            "SOLANA": SolanaAdapter(env=resolved_env),
            "ETHEREUM": EthereumAdapter(env=resolved_env),
        }
    )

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

    app = create_enterprise_v1_app(
        key_lookup=resolved_lookup,
        store=store,
        replay_cache=resolved_replay_cache,
        require_nonce=resolved_require_nonce,
    )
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
        key_record, auth_err = require_v1_auth(
            key_lookup=resolved_lookup,
            allowed_roles=READ_V1_ROLES,
            replay_cache=resolved_replay_cache,
            require_nonce=resolved_require_nonce,
        )
        if auth_err is not None or key_record is None:
            return auth_err
        items = [
            rec
            for rec in store.payment_requests.values()
            if rec.get("tenant_id") == key_record.tenant_id
        ]
        return jsonify({"success": True, "data": items}), 200

    @app.post("/v1/payment-requests/<end_to_end_id>/verify")
    def verify_payment_request(end_to_end_id: str):
        key_record, auth_err = require_v1_auth(
            key_lookup=resolved_lookup,
            allowed_roles=CREATE_PAYMENT_REQUEST_ROLES,
            replay_cache=resolved_replay_cache,
            require_nonce=resolved_require_nonce,
        )
        if auth_err is not None or key_record is None:
            return auth_err

        target = None
        for rec in store.payment_requests.values():
            if rec.get("end_to_end_id") == end_to_end_id or rec.get("id") == end_to_end_id:
                if rec.get("tenant_id") == key_record.tenant_id:
                    target = rec
                    break
        if target is None:
            return error_response(
                "NOT_FOUND",
                f"Solicitud no encontrada: {end_to_end_id}",
                status_code=404,
            )

        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return error_response(
                "INVALID_TX_HASH",
                "Cuerpo JSON inválido",
                status_code=400,
            )
        tx_hash = payload.get("tx_hash")
        if not isinstance(tx_hash, str) or not tx_hash.strip():
            return error_response(
                "INVALID_TX_HASH",
                "El campo tx_hash es obligatorio",
                status_code=400,
            )
        tx_hash = tx_hash.strip()

        # Idempotencia: si ya está VERIFIED con el mismo tx_hash, devolver el comprobante guardado.
        if (
            target.get("status") == "VERIFIED"
            and target.get("verified_tx_hash") == tx_hash
        ):
            return jsonify({"success": True, "data": target}), 200

        network = str(target.get("network", "")).upper()
        adapter = resolved_adapters.get(network)
        if adapter is None:
            return error_response(
                "UNSUPPORTED_NETWORK",
                f"Adaptador de verificación no configurado para red {network}",
                status_code=503,
            )

        expected_dest = str(
            payload.get("destination")
            or target.get("destination")
            or os.environ.get(f"RIELX_{network}_DESTINATION", "")
        )
        try:
            result = adapter.verify_transaction(
                tx_hash,
                expected_destination=expected_dest,
                expected_amount=str(target["amount"]),
                asset_id=str(target["asset_id"]),
                expected_source=payload.get("source"),
            )
        except (StellarAdapterError, SolanaAdapterError, EthereumAdapterError) as exc:
            return error_response(
                exc.code,
                exc.message,
                status_code=422,
                details={"network": network, "tx_hash": tx_hash},
            )
        except Exception:
            logger.warning(
                "Error inesperado verificando transacción [network=%s end_to_end_id=%s]",
                network,
                target.get("end_to_end_id"),
                exc_info=True,
            )
            return error_response(
                "VERIFICATION_ERROR",
                "Error interno al verificar la transacción",
                status_code=503,
                details={"network": network, "tx_hash": tx_hash},
            )

        if result.verified:
            delivered_amount = (
                result.provider_results[0].delivered_amount
                if result.provider_results and result.provider_results[0].delivered_amount is not None
                else str(target["amount"])
            )
            target["status"] = "VERIFIED"
            target["verified_tx_hash"] = tx_hash
            target["verification"] = {
                "network": result.network,
                "asset_id": result.asset_id,
                "tx_hash": result.tx_hash,
                "delivered_amount": str(delivered_amount),
                "discrepancy_detected": result.discrepancy_detected,
                "providers": [
                    {
                        "provider_name": p.provider_name,
                        "verified": p.verified,
                        "delivered_amount": p.delivered_amount,
                        "ledger_index": p.ledger_index,
                        "raw_status": p.raw_status,
                    }
                    for p in result.provider_results
                ],
            }
            _dispatch_payment_verified(target)
            return jsonify({"success": True, "data": target}), 200

        reason = (result.discrepancy_reason or "VERIFICATION_FAILED").strip()
        if reason == "TX_NOT_FOUND":
            status_code = 404
        elif reason == "TX_PENDING":
            status_code = 409
        else:
            status_code = 422

        if result.discrepancy_detected:
            delivered_amt = (
                result.provider_results[0].delivered_amount
                if result.provider_results and result.provider_results[0].delivered_amount is not None
                else None
            )
            reconciliation_discrepancies.append(
                {
                    "id": f"disc_{uuid.uuid4().hex[:12]}",
                    "tenant_id": target.get("tenant_id"),
                    "end_to_end_id": target.get("end_to_end_id"),
                    "network": network,
                    "asset_id": target.get("asset_id"),
                    "type": reason,
                    "status": "OPEN",
                    "expected_amount": str(target.get("amount", "")),
                    "received_amount": str(delivered_amt) if delivered_amt is not None else None,
                    "tx_hash": tx_hash,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
            )

        return error_response(
            reason,
            f"La transacción no pudo verificarse: {reason}",
            status_code=status_code,
            details={
                "end_to_end_id": target.get("end_to_end_id"),
                "network": network,
                "asset_id": target.get("asset_id"),
                "tx_hash": tx_hash,
                "discrepancy_detected": result.discrepancy_detected,
            },
        )

    @app.post("/v1/webhook-endpoints")
    def create_webhook_endpoint():
        key_record, auth_err = require_v1_auth(
            key_lookup=resolved_lookup,
            allowed_roles=WRITE_WEBHOOK_ROLES,
            replay_cache=resolved_replay_cache,
            require_nonce=resolved_require_nonce,
        )
        if auth_err is not None or key_record is None:
            return auth_err

        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return error_response(
                "INVALID_WEBHOOK",
                "Cuerpo JSON inválido",
                status_code=400,
            )
        url = payload.get("url")
        if not isinstance(url, str) or not url.strip().startswith(("http://", "https://")):
            return error_response(
                "INVALID_WEBHOOK",
                "url debe ser HTTP o HTTPS válida",
                status_code=422,
            )
        events = payload.get("events") or ["payment.verified"]
        if not isinstance(events, list) or not all(isinstance(e, str) and e.strip() for e in events):
            return error_response(
                "INVALID_WEBHOOK",
                "events debe ser una lista no vacía de strings",
                status_code=422,
            )

        active_secret = payload.get("secret")
        if not isinstance(active_secret, str) or not active_secret.strip():
            active_secret = secrets.token_hex(24)
        else:
            active_secret = active_secret.strip()

        ep_id = f"whe_{uuid.uuid4().hex[:16]}"
        webhook_secrets[ep_id] = WebhookEndpoint(
            id=ep_id,
            tenant_id=key_record.tenant_id,
            url=url.strip(),
            active_secret=active_secret,
            previous_secret=None,
            enabled=True,
        )
        public_meta = {
            "id": ep_id,
            "tenant_id": key_record.tenant_id,
            "url": url.strip(),
            "events": [e.strip() for e in events],
            "enabled": True,
            "has_active_secret": True,
            "has_previous_secret": False,
            "created_at": int(time.time()),
        }
        webhook_endpoints[ep_id] = public_meta
        return jsonify({"success": True, "data": public_meta}), 201

    @app.get("/v1/webhook-endpoints")
    def list_webhook_endpoints():
        key_record, auth_err = require_v1_auth(
            key_lookup=resolved_lookup,
            allowed_roles=READ_V1_ROLES,
            replay_cache=resolved_replay_cache,
            require_nonce=resolved_require_nonce,
        )
        if auth_err is not None or key_record is None:
            return auth_err
        items = [
            ep
            for ep in webhook_endpoints.values()
            if ep.get("tenant_id") == key_record.tenant_id
        ]
        return jsonify({"success": True, "data": items}), 200

    @app.get("/v1/webhook-deliveries")
    def list_webhook_deliveries():
        key_record, auth_err = require_v1_auth(
            key_lookup=resolved_lookup,
            allowed_roles=READ_V1_ROLES,
            replay_cache=resolved_replay_cache,
            require_nonce=resolved_require_nonce,
        )
        if auth_err is not None or key_record is None:
            return auth_err
        items = [
            {k: v for k, v in d.items() if k != "signature"}
            for d in webhook_deliveries
            if d.get("tenant_id") == key_record.tenant_id
        ]
        return jsonify({"success": True, "data": items}), 200

    @app.get("/v1/reconciliation/runs")
    def list_reconciliation_runs():
        key_record, auth_err = require_v1_auth(
            key_lookup=resolved_lookup,
            allowed_roles=READ_V1_ROLES,
            replay_cache=resolved_replay_cache,
            require_nonce=resolved_require_nonce,
        )
        if auth_err is not None or key_record is None:
            return auth_err
        return jsonify({"success": True, "data": []}), 200

    def _parse_iso_date(raw: str | None) -> date | None:
        if not raw or not raw.strip():
            return None
        try:
            return date.fromisoformat(raw.strip())
        except ValueError:
            return None

    def _row_date_utc(row: dict) -> date:
        raw_ts = row.get("timestamp") or row.get("created_at") or ""
        if isinstance(raw_ts, (int, float)):
            return datetime.fromtimestamp(raw_ts, tz=timezone.utc).date()
        if isinstance(raw_ts, str) and raw_ts.strip():
            text = raw_ts.strip()
            if text.endswith("Z"):
                text = text[:-1] + "+00:00"
            try:
                return datetime.fromisoformat(text).astimezone(timezone.utc).date()
            except ValueError:
                pass
        return datetime.now(timezone.utc).date()

    @app.get("/v1/reconciliation/discrepancies")
    def list_reconciliation_discrepancies():
        key_record, auth_err = require_v1_auth(
            key_lookup=resolved_lookup,
            allowed_roles=READ_V1_ROLES,
            replay_cache=resolved_replay_cache,
            require_nonce=resolved_require_nonce,
        )
        if auth_err is not None or key_record is None:
            return auth_err

        items = [
            d
            for d in reconciliation_discrepancies
            if d.get("tenant_id") == key_record.tenant_id
        ]
        return jsonify({"success": True, "count": len(items), "data": items}), 200

    @app.get("/v1/reports")
    def list_reports():
        key_record, auth_err = require_v1_auth(
            key_lookup=resolved_lookup,
            allowed_roles=READ_V1_ROLES,
            replay_cache=resolved_replay_cache,
            require_nonce=resolved_require_nonce,
        )
        if auth_err is not None or key_record is None:
            return auth_err

        category = (request.args.get("category") or "PAYMENTS_RECEIVED").strip().upper()
        fmt = (request.args.get("format") or "json").strip().lower()
        period = (request.args.get("period") or "month").strip().lower()
        today = datetime.now(timezone.utc).date()

        if fmt not in ("json", "csv"):
            return error_response(
                "INVALID_FORMAT",
                "format debe ser json o csv",
                status_code=422,
            )
        if period not in ("day", "week", "month", "custom"):
            return error_response(
                "INVALID_PERIOD",
                "period debe ser day, week, month o custom",
                status_code=422,
            )

        if period == "day":
            d_from, d_to = today, today
        elif period == "week":
            d_from, d_to = today - timedelta(days=6), today
        elif period == "month":
            d_from, d_to = today - timedelta(days=29), today
        else:
            d_from = _parse_iso_date(request.args.get("date_from"))
            d_to = _parse_iso_date(request.args.get("date_to"))
            if d_from is None or d_to is None:
                return error_response(
                    "INVALID_DATE_RANGE",
                    "date_from y date_to (YYYY-MM-DD) son obligatorios para period=custom",
                    status_code=422,
                )
            if d_from > d_to:
                return error_response(
                    "INVALID_DATE_RANGE",
                    "date_from no puede ser posterior a date_to",
                    status_code=422,
                )

        if category in ("DISCREPANCIES", "RECONCILIATION_DISCREPANCIES"):
            source_rows = [
                r
                for r in reconciliation_discrepancies
                if r.get("tenant_id") == key_record.tenant_id
            ]
        elif category in ("NOTIFICATIONS", "WEBHOOK_DELIVERIES"):
            source_rows = [
                {k: v for k, v in r.items() if k != "signature"}
                for r in webhook_deliveries
                if r.get("tenant_id") == key_record.tenant_id
            ]
        elif category == "PAYMENTS_VERIFIED":
            source_rows = [
                r
                for r in store.payment_requests.values()
                if r.get("tenant_id") == key_record.tenant_id
                and r.get("status") == "VERIFIED"
            ]
        elif category == "PENDING_REQUESTS":
            source_rows = [
                r
                for r in store.payment_requests.values()
                if r.get("tenant_id") == key_record.tenant_id
                and r.get("status") == "PENDING"
            ]
        else:
            source_rows = [
                r
                for r in store.payment_requests.values()
                if r.get("tenant_id") == key_record.tenant_id
            ]

        filtered: list[dict] = []
        for row in source_rows:
            rd = _row_date_utc(row)
            if d_from <= rd <= d_to:
                filtered.append(row)

        if fmt == "csv":
            buf = io.StringIO()
            if filtered:
                keys: list[str] = []
                for row in filtered:
                    for k in row.keys():
                        if k not in keys:
                            keys.append(k)
                writer = csv.DictWriter(buf, fieldnames=keys)
                writer.writeheader()
                for row in filtered:
                    writer.writerow(
                        {
                            k: (
                                json.dumps(v, sort_keys=True)
                                if isinstance(v, (dict, list))
                                else ("" if v is None else str(v))
                            )
                            for k, v in row.items()
                        }
                    )
            filename = f"rielx_{category}_{d_to.isoformat()}_{period}.csv"
            return Response(
                buf.getvalue().encode("utf-8"),
                status=200,
                headers={
                    "Content-Type": "text/csv; charset=utf-8",
                    "Content-Disposition": f'attachment; filename="{filename}"',
                },
            )

        return (
            jsonify(
                {
                    "success": True,
                    "category": category,
                    "period": period,
                    "date_from": d_from.isoformat(),
                    "date_to": d_to.isoformat(),
                    "count": len(filtered),
                    "data": filtered,
                    "rows": filtered,
                }
            ),
            200,
        )

    return app


if __name__ == "__main__":
    dev_env = os.environ.get("RIELX_ENV", "development").strip().lower()
    host = "127.0.0.1"
    port = int(os.environ.get("RIELX_DEV_PORT", "8080"))
    print(f"Rielx dev_server ({dev_env}) escuchando en http://{host}:{port}")
    create_dev_app(env=dev_env).run(host=host, port=port, debug=False)
