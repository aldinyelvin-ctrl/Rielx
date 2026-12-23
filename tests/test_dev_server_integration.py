"""Pruebas de integración local: dev_server <-> Panel Empresarial <-> API V1."""

from datetime import datetime, timedelta, timezone
import json
import time
import uuid

import pytest

from dev_server import create_dev_app
from enterprise_auth import ApiKeyRecord, compute_hmac_signature


def _make_key_lookup():
    keys = {
        "test_local_key": ApiKeyRecord(
            key_id="test_local_key",
            secret="ephemeral_test_secret_only",
            role="DEVELOPER",
            tenant_id="tenant_local_dev",
        )
    }
    return keys, keys.get


def _signed_headers(
    key_id: str,
    secret: str,
    raw_body: bytes,
    idem_key: str | None = None,
    *,
    method: str = "POST",
    path: str = "/v1/payment-requests",
    query_string: str = "",
) -> dict[str, str]:
    ts = str(int(time.time()))
    nonce = f"n_{uuid.uuid4().hex}"
    sig = compute_hmac_signature(
        secret, ts, method, path, raw_body, query_string=query_string, nonce=nonce
    )
    headers = {
        "Content-Type": "application/json",
        "X-Rielx-Key": key_id,
        "X-Rielx-Timestamp": ts,
        "X-Rielx-Nonce": nonce,
        "X-Rielx-Signature": sig,
    }
    if idem_key is not None:
        headers["Idempotency-Key"] = idem_key
    return headers


def test_dev_server_blocks_production_env():
    with pytest.raises(ValueError, match="solo está permitido en development o sandbox"):
        create_dev_app(env="production")


def test_dev_server_cors_restricted_to_local_origins():
    _, lookup = _make_key_lookup()
    app = create_dev_app(env="development", key_lookup=lookup)
    client = app.test_client()

    ok_resp = client.options(
        "/v1/payment-requests",
        headers={"Origin": "http://127.0.0.1:8080"},
    )
    assert ok_resp.headers.get("Access-Control-Allow-Origin") == "http://127.0.0.1:8080"
    assert ok_resp.headers.get("Access-Control-Allow-Origin") != "*"

    bad_resp = client.options(
        "/v1/payment-requests",
        headers={"Origin": "https://evil.example"},
    )
    assert "Access-Control-Allow-Origin" not in bad_resp.headers


def test_dev_server_serves_panel_and_read_only_endpoints():
    _, lookup = _make_key_lookup()
    app = create_dev_app(env="sandbox", key_lookup=lookup)
    client = app.test_client()

    index_resp = client.get("/")
    assert index_resp.status_code == 200
    assert b"POST /v1/payment-requests" in index_resp.data

    for path in (
        "/v1/webhook-endpoints",
        "/v1/webhook-deliveries",
        "/v1/reconciliation/runs",
        "/v1/reports",
    ):
        resp = client.get(
            path,
            headers=_signed_headers(
                "test_local_key",
                "ephemeral_test_secret_only",
                b"",
                method="GET",
                path=path,
            ),
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["success"] is True
        assert body["data"] == []

    # /v1/reconciliation/discrepancies exige firma HMAC
    disc_resp = client.get(
        "/v1/reconciliation/discrepancies",
        headers=_signed_headers(
            "test_local_key",
            "ephemeral_test_secret_only",
            b"",
            method="GET",
            path="/v1/reconciliation/discrepancies",
        ),
    )
    assert disc_resp.status_code == 200
    assert disc_resp.get_json()["data"] == []


def test_dev_server_payment_request_flow_201_200_409_422():
    keys, lookup = _make_key_lookup()
    app = create_dev_app(env="development", key_lookup=lookup)
    client = app.test_client()
    secret = keys["test_local_key"].secret
    expires = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()

    body = {
        "network": "XRPL",
        "asset": "USDC",
        "amount": "25.500000",
        "internal_reference": "INV-DEV-001",
        "expires_at": expires,
    }
    raw = json.dumps(body).encode("utf-8")
    headers = _signed_headers("test_local_key", secret, raw, "idem-int-1")

    res_201 = client.post("/v1/payment-requests", data=raw, headers=headers)
    assert res_201.status_code == 201
    created = res_201.get_json()["data"]
    assert created["amount"] == "25.500000"
    assert created["end_to_end_id"].startswith("E2E-")

    # Replay idempotente -> 200 (con headers HMAC/nonce frescos)
    res_200 = client.post(
        "/v1/payment-requests",
        data=raw,
        headers=_signed_headers("test_local_key", secret, raw, "idem-int-1"),
    )
    assert res_200.status_code == 200
    assert res_200.get_json()["data"]["id"] == created["id"]

    # Conflicto de payload -> 409 IDEMPOTENCY_CONFLICT
    conflict_body = {**body, "amount": "99.00"}
    raw_conflict = json.dumps(conflict_body).encode("utf-8")
    res_409 = client.post(
        "/v1/payment-requests",
        data=raw_conflict,
        headers=_signed_headers("test_local_key", secret, raw_conflict, "idem-int-1"),
    )
    assert res_409.status_code == 409
    assert res_409.get_json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"

    # Float rechazado -> 422 INVALID_AMOUNT
    float_body = {**body, "amount": 10.5}
    raw_float = json.dumps(float_body).encode("utf-8")
    res_422 = client.post(
        "/v1/payment-requests",
        data=raw_float,
        headers=_signed_headers("test_local_key", secret, raw_float, "idem-int-float"),
    )
    assert res_422.status_code == 422
    assert res_422.get_json()["error"]["code"] == "INVALID_AMOUNT"
