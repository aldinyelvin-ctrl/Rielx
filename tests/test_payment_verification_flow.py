"""Pruebas del flujo POST /v1/payment-requests/<end_to_end_id>/verify."""

from datetime import datetime, timedelta, timezone
import json
import time
import uuid

from blockchain_adapter_contract import (
    MultiProviderVerificationResult,
    ProviderVerification,
)
from dev_server import create_dev_app
from enterprise_auth import ApiKeyRecord, compute_hmac_signature
from solana_adapter import SolanaAdapter
from stellar_adapter import StellarAdapter

KEY_ID = "verify_test_key"
SECRET = "verify_test_secret_only"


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


class _StubXRPLAdapter:
    network = "XRPL"

    def verify_transaction(
        self,
        tx_hash: str,
        *,
        expected_destination: str,
        expected_amount: str,
        asset_id: str,
        expected_source=None,
        metadata=None,
    ):
        return MultiProviderVerificationResult(
            verified=True,
            tx_hash=tx_hash,
            network="XRPL",
            asset_id=asset_id,
            discrepancy_detected=False,
            provider_results=(
                ProviderVerification("primary", True, tx_hash, expected_amount, 500, "SUCCESS"),
                ProviderVerification("secondary", True, tx_hash, expected_amount, 500, "SUCCESS"),
            ),
        )


def _create_pr(client, network: str, asset: str, amount: str, idem: str) -> str:
    future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    body = {
        "network": network,
        "asset": asset,
        "amount": amount,
        "internal_reference": f"INV-{network}-{idem}",
        "expires_at": future,
    }
    resp = client.post(
        "/v1/payment-requests",
        data=json.dumps(body),
        headers=_sign("POST", "/v1/payment-requests", body, idem),
    )
    assert resp.status_code == 201
    return resp.get_json()["data"]["end_to_end_id"]


def test_verify_payment_success_and_idempotency_across_networks():
    stellar = StellarAdapter(
        env="sandbox",
        http_fetcher=lambda _u: {
            "successful": True,
            "ledger": 100,
            "destination": "GDEST",
            "asset_type": "native",
            "amount": "12.5000000",
        },
    )
    solana = SolanaAdapter(
        env="sandbox",
        rpc_fetcher=lambda _s: {
            "slot": 200,
            "meta": {"err": None},
            "destination": "SolDest",
            "asset_symbol": "SOL",
            "mint": None,
            "amount": "1.250000000",
        },
    )
    app = create_dev_app(
        env="sandbox",
        key_lookup=_lookup,
        adapters={"XRPL": _StubXRPLAdapter(), "STELLAR": stellar, "SOLANA": solana},
    )
    client = app.test_client()

    # STELLAR
    e2e_xlm = _create_pr(client, "STELLAR", "XLM", "12.5000000", "v-xlm-1")
    v_path = f"/v1/payment-requests/{e2e_xlm}/verify"
    v_body = {"tx_hash": "tx_xlm_ok", "destination": "GDEST"}
    r1 = client.post(v_path, data=json.dumps(v_body), headers=_sign("POST", v_path, v_body))
    assert r1.status_code == 200
    assert r1.get_json()["data"]["status"] == "VERIFIED"
    assert r1.get_json()["data"]["verification"]["delivered_amount"] == "12.5000000"

    # Idempotente -> 200
    r2 = client.post(v_path, data=json.dumps(v_body), headers=_sign("POST", v_path, v_body))
    assert r2.status_code == 200
    assert r2.get_json()["data"]["verified_tx_hash"] == "tx_xlm_ok"

    # SOLANA
    e2e_sol = _create_pr(client, "SOLANA", "SOL", "1.250000000", "v-sol-1")
    sol_path = f"/v1/payment-requests/{e2e_sol}/verify"
    sol_body = {"tx_hash": "sig_sol_ok", "destination": "SolDest"}
    r_sol = client.post(sol_path, data=json.dumps(sol_body), headers=_sign("POST", sol_path, sol_body))
    assert r_sol.status_code == 200
    assert r_sol.get_json()["data"]["status"] == "VERIFIED"

    # XRPL
    e2e_xrp = _create_pr(client, "XRPL", "XRP", "5.000000", "v-xrp-1")
    xrp_path = f"/v1/payment-requests/{e2e_xrp}/verify"
    xrp_body = {"tx_hash": "A" * 64, "destination": "rDest"}
    r_xrp = client.post(xrp_path, data=json.dumps(xrp_body), headers=_sign("POST", xrp_path, xrp_body))
    assert r_xrp.status_code == 200
    assert r_xrp.get_json()["data"]["status"] == "VERIFIED"


def test_verify_errors_preserve_pending_status():
    stellar_map = {
        "tx_missing": None,
        "tx_pending": {"successful": None, "ledger": 50},
        "tx_short": {
            "successful": True,
            "ledger": 60,
            "destination": "GDEST",
            "asset_type": "native",
            "amount": "9.0000000",
        },
    }
    stellar = StellarAdapter(
        env="development",
        http_fetcher=lambda url: stellar_map.get(url.rsplit("/", 1)[-1]),
    )
    app = create_dev_app(env="development", key_lookup=_lookup, adapters={"STELLAR": stellar})
    client = app.test_client()

    e2e = _create_pr(client, "STELLAR", "XLM", "10.0000000", "v-err-1")
    path = f"/v1/payment-requests/{e2e}/verify"

    # Sin firma -> 401
    assert client.post(path, json={"tx_hash": "tx_missing"}).status_code == 401

    # TX_NOT_FOUND -> 404
    b_miss = {"tx_hash": "tx_missing", "destination": "GDEST"}
    r_miss = client.post(path, data=json.dumps(b_miss), headers=_sign("POST", path, b_miss))
    assert r_miss.status_code == 404
    assert r_miss.get_json()["error"]["code"] == "TX_NOT_FOUND"

    # TX_PENDING -> 409
    b_pend = {"tx_hash": "tx_pending", "destination": "GDEST"}
    r_pend = client.post(path, data=json.dumps(b_pend), headers=_sign("POST", path, b_pend))
    assert r_pend.status_code == 409
    assert r_pend.get_json()["error"]["code"] == "TX_PENDING"

    # AMOUNT_MISMATCH -> 422
    b_short = {"tx_hash": "tx_short", "destination": "GDEST"}
    r_short = client.post(path, data=json.dumps(b_short), headers=_sign("POST", path, b_short))
    assert r_short.status_code == 422
    assert r_short.get_json()["error"]["code"] == "AMOUNT_MISMATCH"

    # Solicitud permanece en PENDING
    listed = client.get(
        "/v1/payment-requests",
        headers=_sign("GET", "/v1/payment-requests"),
    ).get_json()["data"]
    assert listed[0]["status"] == "PENDING"
