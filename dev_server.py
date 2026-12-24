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
from typing import Any, Callable

from flask import Flask, Response, jsonify, request, send_from_directory

from asset_catalog import AssetCatalogError, get_asset_spec, validate_amount
from db_pool import create_connection_pool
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
    _canonical_request_hash,
    _parse_iso_future,
    create_enterprise_v1_app,
)
from enterprise_v1_store import EnterpriseStoreProtocol, PostgresEnterpriseStore
from panel_auth import (
    PUBLIC_LOGIN_ERROR,
    SESSION_COOKIE_NAME,
    InMemoryPanelAuthStore,
    PanelAuthStoreProtocol,
    PostgresPanelAuthStore,
    attach_session_cookie,
    clear_session_cookie,
    require_panel_session,
)
from phase6_postgres_stores import (
    PostgresReconciliationStore,
    PostgresReportStore,
    PostgresWebhookStore,
)
from replay_cache_store import PostgresReplayCache
from reports_center import REPORT_CATEGORIES, build_report, export_report
from storage_contract import StorageConflictError
from tenant_auth_store import PostgresAuditStore, PostgresTenantAuthStore

logger = logging.getLogger(__name__)
from blockchain_adapter_contract import BlockchainAdapterProtocol
from ethereum_adapter import EthereumAdapter, EthereumAdapterError
from solana_adapter import SolanaAdapter, SolanaAdapterError
from stellar_adapter import StellarAdapter, StellarAdapterError
from xrpl_adapter import build_xrpl_multiprovider_from_env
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
    "Content-Type, Idempotency-Key, X-CSRF-Token, X-Rielx-Key, "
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
                resp.headers["Access-Control-Allow-Credentials"] = "true"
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
            response.headers["Access-Control-Allow-Credentials"] = "true"
            response.headers["Vary"] = "Origin"
            response.headers["Access-Control-Allow-Methods"] = ALLOWED_METHODS
            response.headers["Access-Control-Allow-Headers"] = ALLOWED_HEADERS
        return response


def _to_iso_utc(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value, tz=timezone.utc).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, str):
        return value
    return str(value)


def _normalize_record_dates(row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in row.items():
        if isinstance(v, datetime):
            out[k] = _to_iso_utc(v)
        elif isinstance(v, date):
            out[k] = v.isoformat()
        else:
            out[k] = v
    return out


def _sanitize_error_label(raw_error: Any) -> str | None:
    if raw_error is None:
        return None
    text = str(raw_error).strip()
    if not text:
        return None
    if text == "DELIVERY_ERROR" or (text.startswith("HTTP ") and text[5:].isdigit()):
        return text
    return "DELIVERY_ERROR"


def _normalize_delivery(row: dict[str, Any]) -> dict[str, Any]:
    clean = _normalize_record_dates({k: v for k, v in row.items() if k != "signature"})
    if "last_error" in clean:
        last_err = clean.pop("last_error")
        if "error" not in clean:
            clean["error"] = _sanitize_error_label(last_err)
    elif "error" in clean:
        clean["error"] = _sanitize_error_label(clean["error"])
    if "created_at" in clean and clean["created_at"] is not None:
        clean["created_at"] = _to_iso_utc(clean["created_at"])
        clean.setdefault("timestamp", clean["created_at"])
    elif "timestamp" in clean and clean["timestamp"] is not None:
        clean["timestamp"] = _to_iso_utc(clean["timestamp"])
    return clean


def _make_auth_lookup(
    auth_store: Any,
    secret_decryptor: Callable[[str], str] | None = None,
) -> Callable[[str], ApiKeyRecord | None]:
    get_record = getattr(auth_store, "get_active_api_key_record", None)
    if callable(get_record):

        def _lookup_record(key_id: str) -> ApiKeyRecord | None:
            record = get_record(key_id)
            if record is None:
                return None
            return record

        return _lookup_record

    if secret_decryptor is None:
        raise ValueError("secret_decryptor requerido cuando se inyecta auth_store sin key_lookup")

    def _lookup(key_id: str) -> ApiKeyRecord | None:
        row = auth_store.get_active_api_key(key_id)
        if row is None:
            return None
        plaintext_secret = secret_decryptor(row["secret_ciphertext"])
        return ApiKeyRecord(
            key_id=row["key_id"],
            secret=plaintext_secret,
            role=row["role"],
            tenant_id=row["tenant_id"],
        )

    return _lookup


def create_dev_app(
    *,
    env: str | None = None,
    key_lookup: Callable[[str], ApiKeyRecord | None] | None = None,
    allowed_origins: frozenset[str] = ALLOWED_LOCAL_ORIGINS,
    adapters: dict[str, BlockchainAdapterProtocol] | None = None,
    webhook_sender: Callable[[str, dict[str, str], bytes], int] | None = None,
    replay_cache: ReplayCacheProtocol | None = None,
    require_nonce: bool | None = None,
    pool: Any | None = None,
    store: EnterpriseStoreProtocol | None = None,
    webhook_store: Any | None = None,
    recon_store: Any | None = None,
    report_store: Any | None = None,
    audit_store: Any | None = None,
    auth_store: Any | None = None,
    secret_decryptor: Callable[[str], str] | None = None,
    key_ring: Any | None = None,
    panel_auth_store: PanelAuthStoreProtocol | None = None,
) -> Flask:
    """Crea la app local de integración Panel <-> Enterprise V1."""
    resolved_env = (
        env if env is not None else os.environ.get("RIELX_ENV", "development")
    ).strip().lower()
    if resolved_env not in ("development", "sandbox"):
        raise ValueError(
            f"dev_server.py solo está permitido en development o sandbox, no en {resolved_env}"
        )

    if replay_cache is not None:
        resolved_replay_cache: ReplayCacheProtocol = replay_cache
    elif pool is not None:
        resolved_replay_cache = PostgresReplayCache(pool=pool, env=resolved_env)
    else:
        resolved_replay_cache = InMemoryReplayCache()
    resolved_require_nonce = (
        (resolved_env in ("sandbox", "production"))
        if require_nonce is None
        else require_nonce
    )

    if pool is not None:
        active_store: EnterpriseStoreProtocol = (
            store if store is not None else PostgresEnterpriseStore(pool=pool, env=resolved_env)
        )
        active_webhook_store = (
            webhook_store
            if webhook_store is not None
            else PostgresWebhookStore(pool=pool, env=resolved_env)
        )
        active_recon_store = (
            recon_store
            if recon_store is not None
            else PostgresReconciliationStore(pool=pool, env=resolved_env)
        )
        active_report_store = (
            report_store
            if report_store is not None
            else PostgresReportStore(pool=pool, env=resolved_env)
        )
        active_audit_store = (
            audit_store
            if audit_store is not None
            else PostgresAuditStore(pool=pool, env=resolved_env)
        )
        active_auth_store = (
            auth_store
            if auth_store is not None
            else (
                PostgresTenantAuthStore(pool=pool, env=resolved_env, keyring=key_ring)
                if key_lookup is None
                else None
            )
        )
        active_panel_auth_store: PanelAuthStoreProtocol = (
            panel_auth_store
            if panel_auth_store is not None
            else PostgresPanelAuthStore(pool=pool, env=resolved_env)
        )
    else:
        active_store = store if store is not None else InMemoryEnterpriseStore()
        active_webhook_store = webhook_store
        active_recon_store = recon_store
        active_report_store = report_store
        active_audit_store = audit_store
        active_auth_store = auth_store
        active_panel_auth_store = (
            panel_auth_store if panel_auth_store is not None else InMemoryPanelAuthStore()
        )

    _ = active_audit_store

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
    if adapters is not None:
        resolved_adapters: dict[str, BlockchainAdapterProtocol] = dict(adapters)
    else:
        resolved_adapters = {
            "STELLAR": StellarAdapter(env=resolved_env),
            "SOLANA": SolanaAdapter(env=resolved_env),
            "ETHEREUM": EthereumAdapter(env=resolved_env),
        }
        xrpl_mp = build_xrpl_multiprovider_from_env(env=resolved_env)
        if xrpl_mp is not None:
            resolved_adapters["XRPL"] = xrpl_mp

    if key_lookup is not None:
        resolved_lookup = key_lookup
    elif active_auth_store is not None:
        resolved_lookup = _make_auth_lookup(active_auth_store, secret_decryptor)
    else:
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

    app = create_enterprise_v1_app(
        key_lookup=resolved_lookup,
        store=active_store,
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
        if filename.startswith(("v1/", "panel/")):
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

    # --- Helpers internos compartidos entre /v1/* (API_KEY) y /panel/api/* (USER) ---
    def _handle_create_payment_request(
        *,
        tenant_id: str,
        actor_type: str,
        actor_id: str,
    ):
        req_id = str(uuid.uuid4())
        idem_key = request.headers.get("Idempotency-Key", "").strip()
        if not idem_key:
            return error_response(
                "INVALID_AMOUNT",
                "Header Idempotency-Key es obligatorio",
                status_code=400,
                details={"header": "Idempotency-Key"},
                request_id=req_id,
            )

        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return error_response(
                "INVALID_AMOUNT",
                "Cuerpo JSON inválido",
                status_code=400,
                request_id=req_id,
            )

        req_hash = _canonical_request_hash(payload)
        existing = active_store.get_idempotency(tenant_id, idem_key)
        if existing is not None:
            saved_hash, _, saved_body = existing
            if saved_hash != req_hash:
                return error_response(
                    "IDEMPOTENCY_CONFLICT",
                    "Idempotency-Key reutilizada con un payload diferente",
                    status_code=409,
                    details={"idempotency_key": idem_key},
                    request_id=req_id,
                )
            return jsonify(saved_body), 200

        network = payload.get("network", "")
        symbol = payload.get("asset") or payload.get("symbol") or ""
        amount_raw = payload.get("amount")

        try:
            asset_spec = get_asset_spec(network, symbol, require_active=True)
            validated_amount = validate_amount(amount_raw, asset_spec)
        except AssetCatalogError as exc:
            return error_response(
                exc.code,
                exc.message,
                status_code=422,
                request_id=req_id,
            )

        expires_dt = _parse_iso_future(payload.get("expires_at"), datetime.now(timezone.utc))
        if expires_dt is None:
            return error_response(
                "INVALID_EXPIRATION",
                "expires_at debe ser una fecha ISO-8601 futura",
                status_code=422,
                request_id=req_id,
            )

        internal_ref = payload.get("internal_reference")
        if not isinstance(internal_ref, str) or not internal_ref.strip():
            return error_response(
                "INVALID_AMOUNT",
                "internal_reference es obligatorio",
                status_code=422,
                details={"field": "internal_reference"},
                request_id=req_id,
            )

        end_to_end_id = payload.get("end_to_end_id")
        if not isinstance(end_to_end_id, str) or not end_to_end_id.strip():
            end_to_end_id = f"E2E-{uuid.uuid4().hex[:16].upper()}"
        else:
            end_to_end_id = end_to_end_id.strip()

        pr_id = f"pr_{uuid.uuid4().hex[:20]}"
        record = {
            "id": pr_id,
            "tenant_id": tenant_id,
            "network": asset_spec.network,
            "symbol": asset_spec.symbol,
            "asset_id": asset_spec.asset_id,
            "amount": str(validated_amount),
            "internal_reference": internal_ref.strip(),
            "commercial_reference": payload.get("commercial_reference"),
            "return_url": payload.get("return_url"),
            "end_to_end_id": end_to_end_id,
            "status": "PENDING",
            "expires_at": expires_dt.isoformat(),
            "non_custodial": True,
        }
        response_body = {"success": True, "data": record}
        active_store.save_payment_request_with_idempotency(
            tenant_id=tenant_id,
            idempotency_key=idem_key,
            request_hash=req_hash,
            payment_request=record,
            status_code=201,
            response_body=response_body,
            actor_type=actor_type,
            actor_id=actor_id,
            req_id=req_id,
        )
        return jsonify(response_body), 201

    def _handle_list_payment_requests(*, tenant_id: str):
        items = [
            _normalize_record_dates(rec)
            for rec in active_store.list_payment_requests(tenant_id)
        ]
        return jsonify({"success": True, "data": items}), 200

    def _handle_verify_payment_request(
        end_to_end_id: str,
        *,
        tenant_id: str,
        actor_type: str,
        actor_id: str,
    ):
        target = active_store.get_payment_request(tenant_id, end_to_end_id)
        if target is None:
            return error_response(
                "NOT_FOUND",
                f"Solicitud no encontrada: {end_to_end_id}",
                status_code=404,
            )
        target = dict(target)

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
            verification_evidence = {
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
            outbox_payload = {
                "event": "payment.verified",
                "end_to_end_id": target.get("end_to_end_id"),
                "payment_request_id": target.get("id"),
                "network": target.get("network"),
                "asset_id": target.get("asset_id"),
                "delivered_amount": str(delivered_amount),
                "tx_hash": tx_hash,
                "status": "VERIFIED",
            }
            if active_webhook_store is not None:
                subscribed_ids = [
                    ep["id"]
                    for ep in active_webhook_store.list_endpoints(
                        tenant_id, enabled_only=True
                    )
                    if "payment.verified" in (ep.get("events") or ["payment.verified"])
                ]
            else:
                subscribed_ids = [
                    ep_id
                    for ep_id, ep_meta in webhook_endpoints.items()
                    if ep_meta["tenant_id"] == tenant_id
                    and ep_meta["enabled"]
                    and "payment.verified" in ep_meta["events"]
                ]

            try:
                ver_result = active_store.mark_payment_verified(
                    tenant_id=tenant_id,
                    end_to_end_id=str(target["end_to_end_id"]),
                    tx_hash=tx_hash,
                    delivered_amount=str(delivered_amount),
                    evidence=verification_evidence,
                    outbox_payload=outbox_payload,
                    subscribed_endpoint_ids=subscribed_ids,
                    actor_type=actor_type,
                    actor_id=actor_id,
                )
            except StorageConflictError as exc:
                return error_response(
                    "VERIFICATION_CONFLICT",
                    str(exc),
                    status_code=409,
                )

            target["status"] = "VERIFIED"
            target["verified_tx_hash"] = tx_hash
            target["verification"] = verification_evidence

            if (
                active_webhook_store is None
                and ver_result.get("outcome") == "VERIFIED"
            ):
                _dispatch_payment_verified(target)

            return jsonify({"success": True, "data": _normalize_record_dates(target)}), 200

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
            disc_id = f"disc_{uuid.uuid4().hex[:12]}"
            if active_recon_store is not None:
                run_id = f"run_{uuid.uuid4().hex[:12]}"
                active_recon_store.save_run(
                    {
                        "run_id": run_id,
                        "tenant_id": tenant_id,
                        "checked_payments": 1,
                        "checked_requests": 1,
                    }
                )
                active_recon_store.record_discrepancy(
                    tenant_id=tenant_id,
                    discrepancy_id=disc_id,
                    run_id=run_id,
                    disc_type=reason,
                    description=f"Discrepancia detectada en verificación: {reason}",
                    evidence={
                        "end_to_end_id": target.get("end_to_end_id"),
                        "network": network,
                        "asset_id": target.get("asset_id"),
                        "expected_amount": str(target.get("amount", "")),
                        "received_amount": (
                            str(delivered_amt) if delivered_amt is not None else None
                        ),
                        "tx_hash": tx_hash,
                    },
                    related_request_id=target.get("id"),
                    actor_type=actor_type,
                    actor_id=actor_id,
                )
            else:
                reconciliation_discrepancies.append(
                    {
                        "id": disc_id,
                        "tenant_id": target.get("tenant_id"),
                        "end_to_end_id": target.get("end_to_end_id"),
                        "network": network,
                        "asset_id": target.get("asset_id"),
                        "type": reason,
                        "status": "OPEN",
                        "expected_amount": str(target.get("amount", "")),
                        "received_amount": (
                            str(delivered_amt) if delivered_amt is not None else None
                        ),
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

    def _handle_create_webhook_endpoint(*, tenant_id: str):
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
        clean_events = [e.strip() for e in events]
        if active_webhook_store is not None:
            active_webhook_store.save_endpoint(
                {
                    "id": ep_id,
                    "tenant_id": tenant_id,
                    "url": url.strip(),
                    "active_secret": active_secret,
                    "previous_secret": None,
                    "enabled": True,
                    "events": clean_events,
                }
            )
        else:
            webhook_secrets[ep_id] = WebhookEndpoint(
                id=ep_id,
                tenant_id=tenant_id,
                url=url.strip(),
                active_secret=active_secret,
                previous_secret=None,
                enabled=True,
            )
        public_meta = {
            "id": ep_id,
            "tenant_id": tenant_id,
            "url": url.strip(),
            "events": clean_events,
            "enabled": True,
            "has_active_secret": True,
            "has_previous_secret": False,
            "created_at": int(time.time()),
        }
        if active_webhook_store is None:
            webhook_endpoints[ep_id] = public_meta
        return jsonify({"success": True, "data": public_meta}), 201

    def _handle_list_webhook_endpoints(*, tenant_id: str):
        if active_webhook_store is not None:
            items = [
                _normalize_record_dates(ep)
                for ep in active_webhook_store.list_endpoints(tenant_id)
            ]
        else:
            items = [
                ep
                for ep in webhook_endpoints.values()
                if ep.get("tenant_id") == tenant_id
            ]
        return jsonify({"success": True, "data": items}), 200

    def _handle_list_webhook_deliveries(*, tenant_id: str):
        if active_webhook_store is not None:
            items = [
                _normalize_delivery(d)
                for d in active_webhook_store.list_deliveries(tenant_id)
            ]
        else:
            items = [
                _normalize_delivery(d)
                for d in webhook_deliveries
                if d.get("tenant_id") == tenant_id
            ]
        return jsonify({"success": True, "data": items}), 200

    def _handle_list_reconciliation_runs(*, tenant_id: str):
        if active_recon_store is not None:
            items = [
                _normalize_record_dates(r)
                for r in active_recon_store.list_runs(tenant_id)
            ]
        else:
            items = []
        return jsonify({"success": True, "data": items}), 200

    def _handle_list_reconciliation_discrepancies(*, tenant_id: str):
        if active_recon_store is not None:
            items = [
                _normalize_record_dates(d)
                for d in active_recon_store.list_discrepancies(tenant_id)
            ]
        else:
            items = [
                d
                for d in reconciliation_discrepancies
                if d.get("tenant_id") == tenant_id
            ]
        return jsonify({"success": True, "count": len(items), "data": items}), 200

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

    def _handle_list_reports(*, tenant_id: str):
        raw_category = (request.args.get("category") or "PAYMENTS_RECEIVED").strip().upper()
        category_aliases = {
            "RECONCILIATION_DISCREPANCIES": "DISCREPANCIES",
            "WEBHOOK_DELIVERIES": "NOTIFICATIONS",
        }
        category = category_aliases.get(raw_category, raw_category)
        fmt = (request.args.get("format") or "json").strip().lower()
        period = (request.args.get("period") or "month").strip().lower()
        today = datetime.now(timezone.utc).date()

        if category not in REPORT_CATEGORIES:
            return error_response(
                "INVALID_CATEGORY",
                f"category no soportada: {raw_category}",
                status_code=422,
            )
        if fmt not in ("json", "csv", "txt", "pdf"):
            return error_response(
                "INVALID_FORMAT",
                "format debe ser json, csv, txt o pdf",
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

        status_map = {
            "PAYMENTS_VERIFIED": "VERIFIED",
            "PENDING_REQUESTS": "PENDING",
            "PARTIAL_PAYMENTS": "PARTIAL",
            "OVERPAID_PAYMENTS": "OVERPAID",
            "EXPIRED_REQUESTS": "EXPIRED",
            "CANCELLED_REQUESTS": "CANCELLED",
        }
        if category == "DISCREPANCIES":
            if active_recon_store is not None:
                source_rows = [
                    _normalize_record_dates(r)
                    for r in active_recon_store.list_discrepancies(tenant_id)
                ]
            else:
                source_rows = [
                    r
                    for r in reconciliation_discrepancies
                    if r.get("tenant_id") == tenant_id
                ]
        elif category == "RECONCILIATIONS":
            if active_recon_store is not None:
                source_rows = [
                    _normalize_record_dates(r)
                    for r in active_recon_store.list_runs(tenant_id)
                ]
            else:
                source_rows = []
        elif category == "NOTIFICATIONS":
            if active_webhook_store is not None:
                source_rows = [
                    _normalize_delivery(r)
                    for r in active_webhook_store.list_deliveries(tenant_id)
                ]
            else:
                source_rows = [
                    _normalize_delivery(r)
                    for r in webhook_deliveries
                    if r.get("tenant_id") == tenant_id
                ]
        elif category in status_map:
            source_rows = [
                _normalize_record_dates(r)
                for r in active_store.list_payment_requests(
                    tenant_id, status=status_map[category]
                )
            ]
        elif category in ("LATE_PAYMENTS", "FEES", "UNASSOCIATED_PAYMENTS"):
            source_rows = []
        else:
            source_rows = [
                _normalize_record_dates(r)
                for r in active_store.list_payment_requests(tenant_id)
            ]

        filtered: list[dict] = []
        for row in source_rows:
            rd = _row_date_utc(row)
            if d_from <= rd <= d_to:
                filtered.append(row)

        if active_report_store is not None:
            active_report_store.save_report_metadata(
                {
                    "id": f"rep_{uuid.uuid4().hex[:16]}",
                    "tenant_id": tenant_id,
                    "category": raw_category,
                    "period_start": d_from.isoformat(),
                    "period_end": d_to.isoformat(),
                    "format": fmt.upper(),
                    "total_records": len(filtered),
                }
            )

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

        if fmt in ("txt", "pdf"):
            report_doc = build_report(
                category=category,
                records=filtered,
                period_start=d_from.isoformat(),
                period_end=d_to.isoformat(),
            )
            exported = export_report(report_doc, fmt.upper())
            mime = "text/plain; charset=utf-8" if fmt == "txt" else "application/pdf"
            filename = f"rielx_{category}_{d_to.isoformat()}_{period}.{fmt}"
            return Response(
                exported,
                status=200,
                headers={
                    "Content-Type": mime,
                    "Content-Disposition": f'attachment; filename="{filename}"',
                },
            )

        return (
            jsonify(
                {
                    "success": True,
                    "category": raw_category,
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

    # --- Endpoints API-to-API /v1/* (HMAC v2 estricto, actor_type=API_KEY) ---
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
        return _handle_list_payment_requests(tenant_id=key_record.tenant_id)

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
        return _handle_verify_payment_request(
            end_to_end_id,
            tenant_id=key_record.tenant_id,
            actor_type="API_KEY",
            actor_id=key_record.key_id,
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
        return _handle_create_webhook_endpoint(tenant_id=key_record.tenant_id)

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
        return _handle_list_webhook_endpoints(tenant_id=key_record.tenant_id)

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
        return _handle_list_webhook_deliveries(tenant_id=key_record.tenant_id)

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
        return _handle_list_reconciliation_runs(tenant_id=key_record.tenant_id)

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
        return _handle_list_reconciliation_discrepancies(tenant_id=key_record.tenant_id)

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
        return _handle_list_reports(tenant_id=key_record.tenant_id)

    # --- Endpoints de sesión humana /panel/api/* (cookie HttpOnly + CSRF, actor_type=USER) ---
    @app.post("/panel/api/auth/login")
    def panel_auth_login():
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return error_response("UNAUTHORIZED", PUBLIC_LOGIN_ERROR, status_code=401)
        email = payload.get("email")
        password = payload.get("password")
        if not isinstance(email, str) or not isinstance(password, str):
            return error_response("UNAUTHORIZED", PUBLIC_LOGIN_ERROR, status_code=401)
        user = active_panel_auth_store.authenticate_user(email, password)
        if user is None:
            return error_response("UNAUTHORIZED", PUBLIC_LOGIN_ERROR, status_code=401)
        raw_token, csrf_token, expires_at = active_panel_auth_store.create_session(
            user_id=user["id"],
            tenant_id=user["tenant_id"],
        )
        resp = jsonify(
            {
                "success": True,
                "user": {
                    "id": user["id"],
                    "email": user["email"],
                    "tenant_id": user["tenant_id"],
                    "role": user["role"],
                },
                "csrf_token": csrf_token,
                "expires_at": _to_iso_utc(expires_at),
            }
        )
        attach_session_cookie(resp, raw_token, env=resolved_env)
        return resp, 200

    @app.post("/panel/api/auth/logout")
    def panel_auth_logout():
        session, auth_err = require_panel_session(
            auth_store=active_panel_auth_store,
            allowed_roles=READ_V1_ROLES,
            require_csrf=True,
        )
        if auth_err is not None or session is None:
            return auth_err
        raw_token = request.cookies.get(SESSION_COOKIE_NAME, "")
        active_panel_auth_store.revoke_session(raw_token, actor_id=session.user_id)
        resp = jsonify({"success": True})
        clear_session_cookie(resp, env=resolved_env)
        return resp, 200

    @app.get("/panel/api/auth/me")
    def panel_auth_me():
        session, auth_err = require_panel_session(
            auth_store=active_panel_auth_store,
            allowed_roles=READ_V1_ROLES,
            require_csrf=False,
        )
        if auth_err is not None or session is None:
            return auth_err
        return (
            jsonify(
                {
                    "success": True,
                    "user": {
                        "id": session.user_id,
                        "email": session.email,
                        "tenant_id": session.tenant_id,
                        "role": session.role,
                    },
                    "csrf_token": session.csrf_token,
                    "expires_at": _to_iso_utc(session.expires_at),
                }
            ),
            200,
        )

    @app.get("/panel/api/payment-requests")
    def panel_list_payment_requests():
        session, auth_err = require_panel_session(
            auth_store=active_panel_auth_store,
            allowed_roles=READ_V1_ROLES,
            require_csrf=False,
        )
        if auth_err is not None or session is None:
            return auth_err
        return _handle_list_payment_requests(tenant_id=session.tenant_id)

    @app.post("/panel/api/payment-requests")
    def panel_create_payment_request():
        session, auth_err = require_panel_session(
            auth_store=active_panel_auth_store,
            allowed_roles=CREATE_PAYMENT_REQUEST_ROLES,
            require_csrf=True,
        )
        if auth_err is not None or session is None:
            return auth_err
        return _handle_create_payment_request(
            tenant_id=session.tenant_id,
            actor_type="USER",
            actor_id=session.user_id,
        )

    @app.post("/panel/api/payment-requests/<end_to_end_id>/verify")
    def panel_verify_payment_request(end_to_end_id: str):
        session, auth_err = require_panel_session(
            auth_store=active_panel_auth_store,
            allowed_roles=CREATE_PAYMENT_REQUEST_ROLES,
            require_csrf=True,
        )
        if auth_err is not None or session is None:
            return auth_err
        return _handle_verify_payment_request(
            end_to_end_id,
            tenant_id=session.tenant_id,
            actor_type="USER",
            actor_id=session.user_id,
        )

    @app.get("/panel/api/webhook-endpoints")
    def panel_list_webhook_endpoints():
        session, auth_err = require_panel_session(
            auth_store=active_panel_auth_store,
            allowed_roles=READ_V1_ROLES,
            require_csrf=False,
        )
        if auth_err is not None or session is None:
            return auth_err
        return _handle_list_webhook_endpoints(tenant_id=session.tenant_id)

    @app.post("/panel/api/webhook-endpoints")
    def panel_create_webhook_endpoint():
        session, auth_err = require_panel_session(
            auth_store=active_panel_auth_store,
            allowed_roles=WRITE_WEBHOOK_ROLES,
            require_csrf=True,
        )
        if auth_err is not None or session is None:
            return auth_err
        return _handle_create_webhook_endpoint(tenant_id=session.tenant_id)

    @app.get("/panel/api/webhook-deliveries")
    def panel_list_webhook_deliveries():
        session, auth_err = require_panel_session(
            auth_store=active_panel_auth_store,
            allowed_roles=READ_V1_ROLES,
            require_csrf=False,
        )
        if auth_err is not None or session is None:
            return auth_err
        return _handle_list_webhook_deliveries(tenant_id=session.tenant_id)

    @app.get("/panel/api/reconciliation/runs")
    def panel_list_reconciliation_runs():
        session, auth_err = require_panel_session(
            auth_store=active_panel_auth_store,
            allowed_roles=READ_V1_ROLES,
            require_csrf=False,
        )
        if auth_err is not None or session is None:
            return auth_err
        return _handle_list_reconciliation_runs(tenant_id=session.tenant_id)

    @app.get("/panel/api/reconciliation/discrepancies")
    def panel_list_reconciliation_discrepancies():
        session, auth_err = require_panel_session(
            auth_store=active_panel_auth_store,
            allowed_roles=READ_V1_ROLES,
            require_csrf=False,
        )
        if auth_err is not None or session is None:
            return auth_err
        return _handle_list_reconciliation_discrepancies(tenant_id=session.tenant_id)

    @app.get("/panel/api/reports")
    def panel_list_reports():
        session, auth_err = require_panel_session(
            auth_store=active_panel_auth_store,
            allowed_roles=READ_V1_ROLES,
            require_csrf=False,
        )
        if auth_err is not None or session is None:
            return auth_err
        return _handle_list_reports(tenant_id=session.tenant_id)

    return app


if __name__ == "__main__":
    dev_env = os.environ.get("RIELX_ENV", "development").strip().lower()
    host = "127.0.0.1"
    port = int(os.environ.get("RIELX_DEV_PORT", "8080"))
    dsn = os.environ.get("RIELX_DEV_DATABASE_URL", "").strip()
    active_pool = None
    if dsn:
        active_pool = create_connection_pool(dsn)
    elif dev_env in ("sandbox", "production"):
        raise RuntimeError(
            f"RIELX_DEV_DATABASE_URL es obligatorio para iniciar en entorno '{dev_env}'"
        )
    print(f"Rielx dev_server ({dev_env}) escuchando en http://{host}:{port}")
    try:
        create_dev_app(env=dev_env, pool=active_pool).run(
            host=host, port=port, debug=False
        )
    finally:
        if active_pool is not None:
            active_pool.close()
