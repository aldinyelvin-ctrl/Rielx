"""Punto HTTP 402 para un recurso protegido de Agent B."""

import os
import time
import uuid

from flask import Flask, jsonify, request

from payment_engine import PaymentEngine
from payment_models import PaymentRequest, PaymentVerificationRequest
from payment_store import PaymentStore
from postgres_payment_store import PostgresPaymentStore
from storage_contract import PaymentStoreProtocol, StorageError


PAYMENT_HEADER = "X-Rielx-Payment"
REQUEST_ID_HEADER = "X-Rielx-Request-ID"

DEFAULT_LEASE_DURATION_MS = 30_000


def is_valid_request_id(value: str) -> bool:
    try:
        parsed = uuid.UUID(value)
        return parsed.version == 4 and str(parsed) == value.lower()
    except (ValueError, AttributeError, TypeError):
        return False


def resolve_payment_store(
    *,
    storage_backend: str | None = None,
    dsn: str | None = None,
    env: str | None = None,
) -> PaymentStoreProtocol:
    """Resuelve el backend de almacenamiento según configuración explícita y entorno."""
    backend = (
        storage_backend
        if storage_backend is not None
        else os.environ.get("RIELX_STORAGE_BACKEND", "sqlite")
    )
    normalized = backend.strip().lower()
    if normalized == "sqlite":
        return PaymentStore()
    if normalized == "postgres":
        resolved_env = (
            env if env is not None else os.environ.get("RIELX_ENV", "development")
        ).strip().lower()
        if resolved_env not in ("development", "sandbox", "production"):
            raise ValueError(f"RIELX_ENV no soportado: {resolved_env}")

        if dsn is not None:
            resolved_dsn = dsn
        elif resolved_env == "sandbox":
            resolved_dsn = os.environ.get("RIELX_SANDBOX_DATABASE_URL")
            if not resolved_dsn or not resolved_dsn.strip():
                raise ValueError(
                    "RIELX_SANDBOX_DATABASE_URL requerido para backend postgres en sandbox"
                )
        elif resolved_env == "development":
            resolved_dsn = (
                os.environ.get("RIELX_DEV_DATABASE_URL")
                or os.environ.get("DATABASE_URL")
            )
            if not resolved_dsn or not resolved_dsn.strip():
                raise ValueError(
                    "RIELX_DEV_DATABASE_URL o DATABASE_URL requerido para backend postgres"
                )
        else:
            resolved_dsn = os.environ.get("RIELX_PROD_DATABASE_URL")
            if not resolved_dsn or not resolved_dsn.strip():
                raise ValueError(
                    "RIELX_PROD_DATABASE_URL requerido para backend postgres en production"
                )
        return PostgresPaymentStore(resolved_dsn.strip())
    raise ValueError(f"Backend de almacenamiento no soportado: {backend}")


def create_agent_b_app(
    engine: PaymentEngine,
    required_payment: PaymentRequest,
    *,
    resource_id: str,
    expected_source: str | None = None,
    payment_store: PaymentStoreProtocol | None = None,
    clock_ms=None,
    lease_duration_ms: int = DEFAULT_LEASE_DURATION_MS,
) -> Flask:
    """Crea un recurso protegido por un pago XRPL previamente validado.

    Cada petición obtiene un identificador de trabajador propio.
    La entrega requiere adquirir un lease y completarlo con su
    fencing token vigente.

    clock_ms permite inyectar un reloj determinista en las pruebas.
    """

    app = Flask(__name__)

    if not isinstance(resource_id, str) or not resource_id.strip():
        raise ValueError("resource_id debe ser texto no vacío")

    if (
        isinstance(lease_duration_ms, bool)
        or not isinstance(lease_duration_ms, int)
        or lease_duration_ms <= 0
    ):
        raise ValueError("lease_duration_ms debe ser un entero positivo")

    if clock_ms is not None and not callable(clock_ms):
        raise TypeError("clock_ms debe ser una función")

    resource_id = resource_id.strip()
    store = payment_store if payment_store is not None else resolve_payment_store()

    def current_time_ms():
        if clock_ms is not None:
            return clock_ms()

        return time.time_ns() // 1_000_000

    def payment_terms():
        return {
            "amount": str(required_payment.amount),
            "asset": {
                "currency": required_payment.asset.currency,
                "issuer": required_payment.asset.issuer,
            },
            "destination": required_payment.destination,
            "network": "XRPL Testnet",
            "payment_header": PAYMENT_HEADER,
        }

    def payment_required(reason: str):
        return (
            jsonify({
                "error": "payment_required",
                "reason": reason,
                "payment": payment_terms(),
            }),
            402,
        )

    def delivery_pending():
        response = jsonify({
            "error": "delivery_in_progress",
            "message": "La entrega está siendo procesada. Reintenta la solicitud.",
        })
        response.status_code = 503
        response.headers["Retry-After"] = "1"
        return response

    @app.get("/resource")
    def protected_resource():
        tx_hash = request.headers.get(PAYMENT_HEADER, "").strip().upper()
        request_id = request.headers.get(REQUEST_ID_HEADER, "").strip()

        if not is_valid_request_id(request_id):
            return jsonify({"error": "invalid_request_id"}), 400

        if not tx_hash:
            return payment_required(
                "Falta el hash de un pago XRPL Testnet"
            )

        # 1. Verificar el pago antes de registrar o recuperar una entrega.
        try:
            verification = engine.verify_payment(
                PaymentVerificationRequest(
                    tx_hash=tx_hash,
                    amount=required_payment.amount,
                    asset=required_payment.asset,
                    destination=required_payment.destination,
                    source=expected_source,
                )
            )
        except (TypeError, ValueError, RuntimeError):
            return payment_required(
                "No fue posible verificar el pago"
            )

        if not verification.verified:
            return payment_required(
                verification.reason or "El pago no cumple los requisitos"
            )

        # 2. Registrar el pago y la entrega de forma atómica.
        try:
            delivery = store.create_delivery(
                tx_hash=tx_hash,
                request_id=request_id,
                resource_id=resource_id,
            )
        except (TypeError, ValueError):
            return jsonify({"error": "invalid_payment_hash"}), 400
        except StorageError:
            app.logger.exception("No fue posible registrar la entrega")
            return jsonify({"error": "payment_store_unavailable"}), 503

        # 3. Un pago asociado a otra solicitud o recurso es un conflicto.
        if delivery["result"] == "conflict":
            return jsonify({"error": "payment_request_conflict"}), 409

        # 4. Si ya se entregó, recuperar la respuesta persistida.
        if delivery.get("status") == "DELIVERED":
            return jsonify(delivery["response"]), 200

        # 5. Adquirir un lease exclusivo para esta petición.
        worker_id = uuid.uuid4().hex

        try:
            claim = store.claim_delivery(
                tx_hash,
                worker_id,
                now_ms=current_time_ms(),
                lease_duration_ms=lease_duration_ms,
            )

            if claim is None:
                saved_delivery = store.get_delivery(tx_hash)

                if (
                    saved_delivery is not None
                    and saved_delivery["status"] == "DELIVERED"
                ):
                    return jsonify(saved_delivery["response"]), 200

                if (
                    saved_delivery is not None
                    and saved_delivery["status"] == "FAILED"
                ):
                    return jsonify({
                        "error": "delivery_failed",
                    }), 500

                return delivery_pending()

        except (TypeError, ValueError):
            app.logger.exception("No fue posible adquirir el lease")
            return jsonify({"error": "delivery_claim_failed"}), 500
        except StorageError:
            app.logger.exception("No fue posible adquirir el lease")
            return jsonify({"error": "payment_store_unavailable"}), 503

        # 6. Construir la respuesta determinista de la entrega.
        response_data = {
            "status": "payment_verified",
            "tx_hash": tx_hash,
            "ledger_index": verification.ledger_index,
        }

        # 7. Completar únicamente con el lease y fencing token adquiridos.
        try:
            completed = store.complete_delivery_with_lease(
                tx_hash,
                worker_id,
                claim["fencing_token"],
                response_data,
                now_ms=current_time_ms(),
            )

            if completed:
                return jsonify(response_data), 200

            # Otro trabajador pudo completar o recuperar la entrega.
            saved_delivery = store.get_delivery(tx_hash)

            if (
                saved_delivery is not None
                and saved_delivery["status"] == "DELIVERED"
            ):
                return jsonify(saved_delivery["response"]), 200

            return delivery_pending()

        except (TypeError, ValueError):
            app.logger.exception("No fue posible completar la entrega")
            return jsonify({"error": "delivery_completion_failed"}), 500
        except StorageError:
            app.logger.exception("No fue posible completar la entrega")
            return jsonify({"error": "payment_store_unavailable"}), 503

    return app
