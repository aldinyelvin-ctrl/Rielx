"""Motor de Webhooks con HMAC-SHA256, rotación de secretos y reintentos auditados."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from dataclasses import dataclass, replace
from typing import Any


@dataclass(frozen=True)
class WebhookEndpoint:
    id: str
    tenant_id: str
    url: str
    active_secret: str
    previous_secret: str | None = None
    enabled: bool = True


@dataclass(frozen=True)
class WebhookDelivery:
    delivery_id: str
    event_id: str
    endpoint_id: str
    event_type: str
    payload: dict[str, Any]
    attempt: int = 1
    status: str = "PENDING"
    created_at: int = 0


def sign_webhook_payload(
    secret: str,
    event_id: str,
    timestamp: str,
    payload_bytes: bytes,
) -> str:
    canonical = f"{timestamp}.{event_id}.".encode("utf-8") + payload_bytes
    return hmac.new(secret.encode("utf-8"), canonical, hashlib.sha256).hexdigest()


def verify_webhook_signature(
    endpoint: WebhookEndpoint,
    *,
    event_id: str,
    timestamp: str,
    payload_bytes: bytes,
    signature: str,
    now_seconds: int | None = None,
    replay_window_seconds: int = 300,
) -> bool:
    try:
        ts_int = int(timestamp)
    except ValueError:
        return False

    current = int(time.time()) if now_seconds is None else now_seconds
    if abs(current - ts_int) > replay_window_seconds:
        return False

    provided = signature.strip().lower()
    secrets_to_check = [endpoint.active_secret]
    if endpoint.previous_secret:
        secrets_to_check.append(endpoint.previous_secret)

    for secret in secrets_to_check:
        expected = sign_webhook_payload(secret, event_id, timestamp, payload_bytes)
        if hmac.compare_digest(expected, provided):
            return True
    return False


def create_delivery(
    *,
    endpoint_id: str,
    event_type: str,
    payload: dict[str, Any],
    now_seconds: int | None = None,
) -> WebhookDelivery:
    ts = int(time.time()) if now_seconds is None else now_seconds
    return WebhookDelivery(
        delivery_id=f"whd_{uuid.uuid4().hex[:16]}",
        event_id=f"evt_{uuid.uuid4().hex[:16]}",
        endpoint_id=endpoint_id,
        event_type=event_type,
        payload=json.loads(json.dumps(payload)),
        attempt=1,
        status="PENDING",
        created_at=ts,
    )


def retry_delivery(delivery: WebhookDelivery) -> WebhookDelivery:
    """Crea un nuevo intento conservando event_id y payload originales."""
    return replace(
        delivery,
        delivery_id=f"whd_{uuid.uuid4().hex[:16]}",
        attempt=delivery.attempt + 1,
        status="PENDING",
    )
