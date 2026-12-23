"""Núcleo de API Enterprise V1 para Rielx (POST /v1/payment-requests)."""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from flask import Flask, jsonify, request

from asset_catalog import AssetCatalogError, get_asset_spec, validate_amount
from enterprise_auth import (
    CREATE_PAYMENT_REQUEST_ROLES,
    ApiKeyRecord,
    InMemoryReplayCache,
    ReplayCacheProtocol,
    error_response,
    require_v1_auth,
)
from enterprise_v1_store import EnterpriseStoreProtocol


class InMemoryEnterpriseStore:
    """Almacén en memoria para pruebas unitarias de Enterprise V1."""

    def __init__(self) -> None:
        self.payment_requests: dict[str, dict[str, Any]] = {}
        self.idempotency: dict[tuple[str, str], tuple[str, int, dict[str, Any]]] = {}

    def get_idempotency(
        self, tenant_id: str, idempotency_key: str
    ) -> tuple[str, int, dict[str, Any]] | None:
        return self.idempotency.get((tenant_id, idempotency_key))

    def save_payment_request_with_idempotency(
        self,
        *,
        tenant_id: str,
        idempotency_key: str,
        request_hash: str,
        payment_request: dict[str, Any],
        status_code: int,
        response_body: dict[str, Any],
    ) -> None:
        self.payment_requests[payment_request["id"]] = payment_request
        self.idempotency[(tenant_id, idempotency_key)] = (
            request_hash,
            status_code,
            response_body,
        )


def _canonical_request_hash(payload: dict[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _parse_iso_future(expires_at_raw: Any, now_dt: datetime) -> datetime | None:
    if not isinstance(expires_at_raw, str) or not expires_at_raw.strip():
        return None
    text = expires_at_raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    if parsed <= now_dt:
        return None
    return parsed.astimezone(timezone.utc)


def create_enterprise_v1_app(
    *,
    key_lookup: Callable[[str], ApiKeyRecord | None],
    store: EnterpriseStoreProtocol | None = None,
    clock_utc: Callable[[], datetime] | None = None,
    replay_cache: ReplayCacheProtocol | None = None,
    require_nonce: bool = False,
) -> Flask:
    app = Flask(__name__)
    enterprise_store = store if store is not None else InMemoryEnterpriseStore()
    active_replay_cache = (
        replay_cache if replay_cache is not None else InMemoryReplayCache()
    )

    def now_utc() -> datetime:
        if clock_utc is not None:
            return clock_utc()
        return datetime.now(timezone.utc)

    @app.post("/v1/payment-requests")
    def create_payment_request():
        req_id = str(uuid.uuid4())
        key_record, auth_err = require_v1_auth(
            key_lookup=key_lookup,
            allowed_roles=CREATE_PAYMENT_REQUEST_ROLES,
            now_seconds=int(now_utc().timestamp()),
            replay_cache=active_replay_cache,
            require_nonce=require_nonce,
            request_id=req_id,
        )
        if auth_err is not None or key_record is None:
            return auth_err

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
        existing = enterprise_store.get_idempotency(key_record.tenant_id, idem_key)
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

        expires_dt = _parse_iso_future(payload.get("expires_at"), now_utc())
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
            "tenant_id": key_record.tenant_id,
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

        enterprise_store.save_payment_request_with_idempotency(
            tenant_id=key_record.tenant_id,
            idempotency_key=idem_key,
            request_hash=req_hash,
            payment_request=record,
            status_code=201,
            response_body=response_body,
        )
        return jsonify(response_body), 201

    return app
