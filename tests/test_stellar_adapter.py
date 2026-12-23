"""Pruebas del adaptador Stellar Testnet y su integración con API Enterprise V1."""

from datetime import datetime, timedelta, timezone
import json
import uuid

import pytest

from asset_catalog import get_asset_spec
from blockchain_adapter_contract import BlockchainAdapterProtocol
from enterprise_auth import ApiKeyRecord, compute_hmac_signature
from enterprise_v1_api import create_enterprise_v1_app
from stellar_adapter import StellarAdapter, StellarAdapterError

FIXED_NOW = datetime(2026, 12, 22, 23, 0, 0, tzinfo=timezone.utc)
KEYS = {
    "key_dev": ApiKeyRecord("key_dev", "secret_dev", "DEVELOPER", "tenant_1"),
}


def _signed_headers(body: dict, idem_key: str) -> dict[str, str]:
    raw = json.dumps(body).encode("utf-8")
    ts = str(int(FIXED_NOW.timestamp()))
    nonce = f"n_{uuid.uuid4().hex}"
    sig = compute_hmac_signature(
        KEYS["key_dev"].secret, ts, "POST", "/v1/payment-requests", raw, nonce=nonce
    )
    return {
        "Content-Type": "application/json",
        "X-Rielx-Key": "key_dev",
        "X-Rielx-Timestamp": ts,
        "X-Rielx-Nonce": nonce,
        "X-Rielx-Signature": sig,
        "Idempotency-Key": idem_key,
    }


def test_stellar_adapter_blocks_production_and_mainnet():
    with pytest.raises(ValueError, match="solo está permitido en development/sandbox"):
        StellarAdapter(env="production")

    with pytest.raises(ValueError, match="solo está permitido en development/sandbox"):
        StellarAdapter(env="mainnet")

    with pytest.raises(ValueError, match="Mainnet no está permitido"):
        StellarAdapter(env="sandbox", horizon_url="https://horizon.stellar.org")


def test_stellar_adapter_protocol_and_decimal_validation():
    adapter = StellarAdapter(
        env="sandbox",
        usdc_issuer="GBBD47IF6LWK7P7MDEVSCWR7DPUWV3NY3DTQEVFL4NAT4AQH3ZLLFLA5",
        http_fetcher=lambda _url: {
            "successful": True,
            "ledger": 123456,
            "destination": "GDESTINATION",
            "source_account": "GSOURCE",
            "asset_type": "native",
            "asset_code": "XLM",
            "amount": "25.1234567",
        },
    )
    assert isinstance(adapter, BlockchainAdapterProtocol)

    ok_res = adapter.verify_transaction(
        "tx_xlm_01",
        expected_destination="GDESTINATION",
        expected_amount="25.1234567",
        asset_id="stellar:XLM:native",
    )
    assert ok_res.verified is True
    assert ok_res.discrepancy_detected is False
    assert ok_res.provider_results[0].delivered_amount == "25.1234567"

    with pytest.raises(StellarAdapterError) as float_err:
        adapter.verify_transaction(
            "tx_xlm_02",
            expected_destination="GDESTINATION",
            expected_amount=25.12,  # type: ignore[arg-type]
            asset_id="stellar:XLM:native",
        )
    assert float_err.value.code == "INVALID_AMOUNT"

    with pytest.raises(StellarAdapterError) as asset_err:
        adapter.verify_transaction(
            "tx_xlm_03",
            expected_destination="GDESTINATION",
            expected_amount="10.00",
            asset_id="stellar:BTC:issuer",
        )
    assert asset_err.value.code == "UNSUPPORTED_ASSET"


def test_stellar_adapter_detects_discrepancies_not_found_and_pending():
    missing_adapter = StellarAdapter(env="development", http_fetcher=lambda _u: None)
    r_missing = missing_adapter.verify_transaction(
        "tx_missing",
        expected_destination="GDEST",
        expected_amount="10.00",
        asset_id="stellar:XLM:native",
    )
    assert r_missing.verified is False
    assert r_missing.discrepancy_detected is True
    assert r_missing.discrepancy_reason == "TX_NOT_FOUND"

    pending_adapter = StellarAdapter(
        env="development", http_fetcher=lambda _u: {"successful": None, "ledger": 99}
    )
    r_pending = pending_adapter.verify_transaction(
        "tx_pending",
        expected_destination="GDEST",
        expected_amount="10.00",
        asset_id="stellar:XLM:native",
    )
    assert r_pending.verified is False
    assert r_pending.discrepancy_reason == "TX_PENDING"

    mismatch_adapter = StellarAdapter(
        env="development",
        usdc_issuer="GISSUER",
        http_fetcher=lambda _u: {
            "successful": True,
            "ledger": 200,
            "destination": "GWRONG",
            "asset_type": "credit_alphanum4",
            "asset_code": "USDC",
            "asset_issuer": "GISSUER",
            "amount": "9.00",
        },
    )
    r_mismatch = mismatch_adapter.verify_transaction(
        "tx_mismatch",
        expected_destination="GDEST",
        expected_amount="10.00",
        asset_id="stellar:USDC:issuer",
    )
    assert r_mismatch.verified is False
    assert r_mismatch.discrepancy_detected is True
    assert "DESTINATION_MISMATCH" in (r_mismatch.discrepancy_reason or "")
    assert "AMOUNT_MISMATCH" in (r_mismatch.discrepancy_reason or "")


def test_enterprise_v1_stellar_flow_without_breaking_xrpl():
    app = create_enterprise_v1_app(key_lookup=KEYS.get, clock_utc=lambda: FIXED_NOW)
    client = app.test_client()
    future = (FIXED_NOW + timedelta(hours=1)).isoformat()

    stellar_body = {
        "network": "STELLAR",
        "asset": "XLM",
        "amount": "42.1234567",
        "internal_reference": "INV-XLM-001",
        "expires_at": future,
    }
    headers = _signed_headers(stellar_body, "idem-xlm-1")
    res_201 = client.post(
        "/v1/payment-requests", data=json.dumps(stellar_body), headers=headers
    )
    assert res_201.status_code == 201
    created = res_201.get_json()["data"]
    assert created["network"] == "STELLAR"
    assert created["symbol"] == "XLM"
    assert created["asset_id"] == "stellar:XLM:native"
    assert created["amount"] == "42.1234567"
    assert created["non_custodial"] is True

    # Replay idempotente -> 200 (headers HMAC/nonce frescos)
    res_200 = client.post(
        "/v1/payment-requests",
        data=json.dumps(stellar_body),
        headers=_signed_headers(stellar_body, "idem-xlm-1"),
    )
    assert res_200.status_code == 200
    assert res_200.get_json()["data"]["id"] == created["id"]

    # Float rechazado -> 422 INVALID_AMOUNT
    bad_body = {**stellar_body, "amount": 42.5}
    res_422 = client.post(
        "/v1/payment-requests",
        data=json.dumps(bad_body),
        headers=_signed_headers(bad_body, "idem-xlm-bad"),
    )
    assert res_422.status_code == 422
    assert res_422.get_json()["error"]["code"] == "INVALID_AMOUNT"

    # XRPL sigue intacto -> 201
    xrpl_body = {
        "network": "XRPL",
        "asset": "XRP",
        "amount": "15.000000",
        "internal_reference": "INV-XRP-001",
        "expires_at": future,
    }
    res_xrpl = client.post(
        "/v1/payment-requests",
        data=json.dumps(xrpl_body),
        headers=_signed_headers(xrpl_body, "idem-xrp-ok"),
    )
    assert res_xrpl.status_code == 201
    assert res_xrpl.get_json()["data"]["asset_id"] == "xrpl:XRP:native"

    # Catálogo confirma STELLAR USDC activo con 7 decimales
    spec = get_asset_spec("STELLAR", "USDC", require_active=True)
    assert spec.decimals == 7
