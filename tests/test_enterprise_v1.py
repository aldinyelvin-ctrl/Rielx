"""Pruebas unitarias de API Enterprise V1 (auth HMAC, roles, activos, idempotencia)."""

from datetime import datetime, timedelta, timezone
import json
import uuid

from enterprise_auth import ApiKeyRecord, compute_hmac_signature
from enterprise_v1_api import create_enterprise_v1_app

FIXED_NOW = datetime(2026, 12, 20, 12, 0, 0, tzinfo=timezone.utc)

KEYS = {
    "key_dev": ApiKeyRecord("key_dev", "secret_dev", "DEVELOPER", "tenant_1"),
    "key_viewer": ApiKeyRecord("key_viewer", "secret_viewer", "VIEWER", "tenant_1"),
}


def _signed_headers(key_id: str, body: dict, idem_key: str = "idem-1") -> dict[str, str]:
    raw = json.dumps(body).encode("utf-8")
    ts = str(int(FIXED_NOW.timestamp()))
    nonce = f"n_{uuid.uuid4().hex}"
    sig = compute_hmac_signature(
        KEYS[key_id].secret, ts, "POST", "/v1/payment-requests", raw, nonce=nonce
    )
    return {
        "Content-Type": "application/json",
        "X-Rielx-Key": key_id,
        "X-Rielx-Timestamp": ts,
        "X-Rielx-Nonce": nonce,
        "X-Rielx-Signature": sig,
        "Idempotency-Key": idem_key,
    }


def _make_client():
    app = create_enterprise_v1_app(
        key_lookup=KEYS.get,
        clock_utc=lambda: FIXED_NOW,
    )
    return app.test_client()


def test_enterprise_v1_unauthorized_and_forbidden():
    client = _make_client()
    body = {
        "network": "XRPL",
        "asset": "XRP",
        "amount": "25.50",
        "internal_reference": "inv-001",
        "expires_at": (FIXED_NOW + timedelta(hours=1)).isoformat(),
    }

    # Sin firma -> 401 UNAUTHORIZED
    res_unauth = client.post("/v1/payment-requests", json=body)
    assert res_unauth.status_code == 401
    err = res_unauth.get_json()
    assert err["success"] is False
    assert err["error"]["code"] == "UNAUTHORIZED"
    assert "request_id" in err["error"]

    # Rol VIEWER -> 403 FORBIDDEN
    res_forb = client.post(
        "/v1/payment-requests",
        data=json.dumps(body),
        headers=_signed_headers("key_viewer", body),
    )
    assert res_forb.status_code == 403
    assert res_forb.get_json()["error"]["code"] == "FORBIDDEN"


def test_enterprise_v1_idempotency_201_200_409():
    client = _make_client()
    body = {
        "network": "XRPL",
        "asset": "RLUSD",
        "amount": "100.00",
        "internal_reference": "inv-100",
        "expires_at": (FIXED_NOW + timedelta(hours=2)).isoformat(),
    }
    headers = _signed_headers("key_dev", body, idem_key="idem-abc")

    res1 = client.post("/v1/payment-requests", data=json.dumps(body), headers=headers)
    assert res1.status_code == 201
    data1 = res1.get_json()["data"]
    assert data1["amount"] == "100.00"
    assert data1["non_custodial"] is True
    assert data1["end_to_end_id"].startswith("E2E-")

    # Misma clave + mismo payload -> 200 con resultado original (headers HMAC/nonce frescos)
    res2 = client.post(
        "/v1/payment-requests",
        data=json.dumps(body),
        headers=_signed_headers("key_dev", body, idem_key="idem-abc"),
    )
    assert res2.status_code == 200
    assert res2.get_json()["data"]["id"] == data1["id"]

    # Misma clave + payload distinto -> 409 IDEMPOTENCY_CONFLICT
    other_body = {**body, "amount": "200.00"}
    headers_other = _signed_headers("key_dev", other_body, idem_key="idem-abc")
    res3 = client.post(
        "/v1/payment-requests", data=json.dumps(other_body), headers=headers_other
    )
    assert res3.status_code == 409
    assert res3.get_json()["error"]["code"] == "IDEMPOTENCY_CONFLICT"


def test_enterprise_v1_validates_assets_decimals_and_expiration():
    client = _make_client()
    future = (FIXED_NOW + timedelta(hours=1)).isoformat()

    # Float rechazado -> INVALID_AMOUNT
    b_float = {
        "network": "XRPL",
        "asset": "XRP",
        "amount": 10.5,
        "internal_reference": "inv-f",
        "expires_at": future,
    }
    r_float = client.post(
        "/v1/payment-requests",
        data=json.dumps(b_float),
        headers=_signed_headers("key_dev", b_float, "idem-f"),
    )
    assert r_float.status_code == 422
    assert r_float.get_json()["error"]["code"] == "INVALID_AMOUNT"

    # Red no admitida -> UNSUPPORTED_NETWORK
    b_net = {
        "network": "BITCOIN",
        "asset": "BTC",
        "amount": "10.00",
        "internal_reference": "inv-n",
        "expires_at": future,
    }
    r_net = client.post(
        "/v1/payment-requests",
        data=json.dumps(b_net),
        headers=_signed_headers("key_dev", b_net, "idem-n"),
    )
    assert r_net.status_code == 422
    assert r_net.get_json()["error"]["code"] == "UNSUPPORTED_NETWORK"

    # Activo no admitido -> UNSUPPORTED_ASSET
    b_asset = {
        "network": "XRPL",
        "asset": "BTC",
        "amount": "1.00",
        "internal_reference": "inv-a",
        "expires_at": future,
    }
    r_asset = client.post(
        "/v1/payment-requests",
        data=json.dumps(b_asset),
        headers=_signed_headers("key_dev", b_asset, "idem-a"),
    )
    assert r_asset.status_code == 422
    assert r_asset.get_json()["error"]["code"] == "UNSUPPORTED_ASSET"

    # Expiración pasada -> INVALID_EXPIRATION
    b_exp = {
        "network": "XRPL",
        "asset": "XRP",
        "amount": "10.00",
        "internal_reference": "inv-e",
        "expires_at": (FIXED_NOW - timedelta(minutes=1)).isoformat(),
    }
    r_exp = client.post(
        "/v1/payment-requests",
        data=json.dumps(b_exp),
        headers=_signed_headers("key_dev", b_exp, "idem-e"),
    )
    assert r_exp.status_code == 422
    assert r_exp.get_json()["error"]["code"] == "INVALID_EXPIRATION"
