"""Pruebas del flujo completo de Webhooks (registro, entrega HMAC y auditoría)."""

from datetime import datetime, timedelta, timezone
import json
import time
import uuid

from dev_server import create_dev_app
from enterprise_auth import ApiKeyRecord, compute_hmac_signature
from stellar_adapter import StellarAdapter
from webhooks_engine import WebhookEndpoint, verify_webhook_signature

KEY_ID = "wh_test_key"
SECRET = "wh_api_secret_only"
WH_SECRET = "wh_endpoint_secret_only"


def _lookup(key_id: str):
    if key_id == KEY_ID:
        return ApiKeyRecord(KEY_ID, SECRET, "DEVELOPER", "tenant_local_dev")
    return None


def _sign(method: str, path: str, body: dict | None = None, idem_key: str | None = None) -> dict[str, str]:
    raw = b"" if body is None else json.dumps(body).encode("utf-8")
    ts = str(int(time.time()))
    nonce = f"n_{uuid.uuid4().hex}"
    sig = compute_hmac_signature(SECRET, ts, method, path, raw, nonce=nonce)
    headers = {
        "X-Rielx-Key": KEY_ID,
        "X-Rielx-Timestamp": ts,
        "X-Rielx-Nonce": nonce,
        "X-Rielx-Signature": sig,
    }
    if body is not None:
        headers["Content-Type"] = "application/json"
    if idem_key:
        headers["Idempotency-Key"] = idem_key
    return headers


def test_webhook_register_list_and_signed_dispatch_no_duplicate():
    captured: list[tuple[str, dict[str, str], bytes]] = []

    def fake_sender(url: str, headers: dict[str, str], body: bytes) -> int:
        captured.append((url, headers, body))
        return 200

    stellar = StellarAdapter(
        env="sandbox",
        http_fetcher=lambda _u: {
            "successful": True,
            "ledger": 300,
            "destination": "GDEST",
            "asset_type": "native",
            "amount": "25.5000000",
        },
    )
    app = create_dev_app(
        env="sandbox",
        key_lookup=_lookup,
        adapters={"STELLAR": stellar},
        webhook_sender=fake_sender,
    )
    client = app.test_client()

    # Sin firma -> 401
    assert client.post("/v1/webhook-endpoints", json={"url": "https://ex.local/wh"}).status_code == 401

    # Registrar endpoint -> 201 sin exponer el secreto
    ep_body = {
        "url": "https://merchant.local/hooks/rielx",
        "events": ["payment.verified"],
        "secret": WH_SECRET,
    }
    r_ep = client.post(
        "/v1/webhook-endpoints",
        data=json.dumps(ep_body),
        headers=_sign("POST", "/v1/webhook-endpoints", ep_body),
    )
    assert r_ep.status_code == 201
    ep_data = r_ep.get_json()["data"]
    assert ep_data["has_active_secret"] is True
    assert "secret" not in ep_data
    assert "active_secret" not in ep_data

    # Listar endpoints -> 200 sin secreto
    listed = client.get(
        "/v1/webhook-endpoints",
        headers=_sign("GET", "/v1/webhook-endpoints"),
    )
    assert listed.status_code == 200
    assert len(listed.get_json()["data"]) == 1
    assert "active_secret" not in listed.get_json()["data"][0]

    # Crear y verificar solicitud -> dispara payment.verified firmado
    future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    pr_body = {
        "network": "STELLAR",
        "asset": "XLM",
        "amount": "25.5000000",
        "internal_reference": "INV-WH-1",
        "expires_at": future,
    }
    r_pr = client.post(
        "/v1/payment-requests",
        data=json.dumps(pr_body),
        headers=_sign("POST", "/v1/payment-requests", pr_body, "idem-wh-1"),
    )
    assert r_pr.status_code == 201
    e2e = r_pr.get_json()["data"]["end_to_end_id"]

    v_path = f"/v1/payment-requests/{e2e}/verify"
    v_body = {"tx_hash": "tx_wh_ok", "destination": "GDEST"}
    r_v1 = client.post(v_path, data=json.dumps(v_body), headers=_sign("POST", v_path, v_body))
    assert r_v1.status_code == 200
    assert r_v1.get_json()["data"]["status"] == "VERIFIED"

    # Validar firma criptográfica HMAC-SHA256 del webhook enviado
    assert len(captured) == 1
    sent_url, sent_headers, sent_body = captured[0]
    assert sent_url == "https://merchant.local/hooks/rielx"
    ep_obj = WebhookEndpoint(
        id=ep_data["id"],
        tenant_id="tenant_local_dev",
        url=sent_url,
        active_secret=WH_SECRET,
    )
    assert verify_webhook_signature(
        ep_obj,
        event_id=sent_headers["X-Rielx-Event-Id"],
        timestamp=sent_headers["X-Rielx-Webhook-Timestamp"],
        payload_bytes=sent_body,
        signature=sent_headers["X-Rielx-Webhook-Signature"],
    )
    sent_json = json.loads(sent_body.decode("utf-8"))
    assert sent_json["delivered_amount"] == "25.5000000"
    assert sent_json["end_to_end_id"] == e2e

    # Replay idempotente del mismo tx_hash -> NO duplica webhook
    r_v2 = client.post(v_path, data=json.dumps(v_body), headers=_sign("POST", v_path, v_body))
    assert r_v2.status_code == 200
    assert len(captured) == 1

    # Historial de entregas
    deliveries = client.get(
        "/v1/webhook-deliveries",
        headers=_sign("GET", "/v1/webhook-deliveries"),
    ).get_json()["data"]
    assert len(deliveries) == 1
    assert deliveries[0]["status"] == "DELIVERED"
    assert deliveries[0]["http_status"] == 200


def test_webhook_failure_is_retryable_and_keeps_payment_verified():
    def failing_sender(_url: str, _headers: dict[str, str], _body: bytes) -> int:
        raise TimeoutError("receiver timeout")

    stellar = StellarAdapter(
        env="development",
        http_fetcher=lambda _u: {
            "successful": True,
            "ledger": 301,
            "destination": "GDEST",
            "asset_type": "native",
            "amount": "10.0000000",
        },
    )
    app = create_dev_app(
        env="development",
        key_lookup=_lookup,
        adapters={"STELLAR": stellar},
        webhook_sender=failing_sender,
    )
    client = app.test_client()

    ep_body = {
        "url": "https://merchant.local/hooks/fail",
        "events": ["payment.verified"],
        "secret": WH_SECRET,
    }
    assert client.post(
        "/v1/webhook-endpoints",
        data=json.dumps(ep_body),
        headers=_sign("POST", "/v1/webhook-endpoints", ep_body),
    ).status_code == 201

    future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    pr_body = {
        "network": "STELLAR",
        "asset": "XLM",
        "amount": "10.0000000",
        "internal_reference": "INV-WH-FAIL",
        "expires_at": future,
    }
    e2e = client.post(
        "/v1/payment-requests",
        data=json.dumps(pr_body),
        headers=_sign("POST", "/v1/payment-requests", pr_body, "idem-wh-fail"),
    ).get_json()["data"]["end_to_end_id"]

    v_path = f"/v1/payment-requests/{e2e}/verify"
    v_body = {"tx_hash": "tx_wh_fail", "destination": "GDEST"}
    r_ver = client.post(v_path, data=json.dumps(v_body), headers=_sign("POST", v_path, v_body))
    assert r_ver.status_code == 200
    assert r_ver.get_json()["data"]["status"] == "VERIFIED"

    deliveries = client.get(
        "/v1/webhook-deliveries",
        headers=_sign("GET", "/v1/webhook-deliveries"),
    ).get_json()["data"]
    assert len(deliveries) == 1
    assert deliveries[0]["status"] == "RETRYABLE"
    assert deliveries[0]["error"] == "DELIVERY_ERROR"
