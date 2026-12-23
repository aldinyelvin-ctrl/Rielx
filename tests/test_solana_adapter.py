"""Pruebas del adaptador Solana Devnet y su integración con API Enterprise V1."""

from datetime import datetime, timedelta, timezone
import json
import uuid

import pytest

from asset_catalog import get_asset_spec
from blockchain_adapter_contract import BlockchainAdapterProtocol
from enterprise_auth import ApiKeyRecord, compute_hmac_signature
from enterprise_v1_api import create_enterprise_v1_app
from solana_adapter import SolanaAdapter, SolanaAdapterError

FIXED_NOW = datetime(2026, 12, 22, 23, 20, 0, tzinfo=timezone.utc)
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


def test_solana_adapter_blocks_production_and_mainnet():
    with pytest.raises(ValueError, match="solo está permitido en development/sandbox"):
        SolanaAdapter(env="production")

    with pytest.raises(ValueError, match="solo está permitido en development/sandbox"):
        SolanaAdapter(env="mainnet")

    with pytest.raises(ValueError, match="solo está permitido en development/sandbox"):
        SolanaAdapter(env="mainnet-beta")

    with pytest.raises(ValueError, match="Mainnet no está permitido"):
        SolanaAdapter(env="sandbox", rpc_url="https://api.mainnet-beta.solana.com")


def test_solana_adapter_protocol_and_decimal_validation():
    adapter = SolanaAdapter(
        env="sandbox",
        usdc_mint="4zMMC9srt5Ri5X14GAgXhaHii3GnPAEERYPJgZJDncDU",
        rpc_fetcher=lambda _sig: {
            "slot": 987654,
            "meta": {"err": None},
            "destination": "SolDest1111111111111111111111111111111111",
            "source": "SolSrc11111111111111111111111111111111111",
            "asset_symbol": "SOL",
            "mint": None,
            "amount": "1.123456789",
        },
    )
    assert isinstance(adapter, BlockchainAdapterProtocol)

    ok_res = adapter.verify_transaction(
        "sig_sol_01",
        expected_destination="SolDest1111111111111111111111111111111111",
        expected_amount="1.123456789",
        asset_id="solana:SOL:native",
    )
    assert ok_res.verified is True
    assert ok_res.discrepancy_detected is False
    assert ok_res.provider_results[0].delivered_amount == "1.123456789"

    # Float rechazado
    with pytest.raises(SolanaAdapterError) as float_err:
        adapter.verify_transaction(
            "sig_sol_02",
            expected_destination="SolDest1111111111111111111111111111111111",
            expected_amount=1.25,  # type: ignore[arg-type]
            asset_id="solana:SOL:native",
        )
    assert float_err.value.code == "INVALID_AMOUNT"

    # USDC > 6 decimales rechazado
    with pytest.raises(SolanaAdapterError) as prec_err:
        adapter.verify_transaction(
            "sig_usdc_01",
            expected_destination="SolDest1111111111111111111111111111111111",
            expected_amount="1.1234567",
            asset_id="solana:USDC:mint",
        )
    assert prec_err.value.code == "INVALID_AMOUNT"

    # Activo no soportado
    with pytest.raises(SolanaAdapterError) as asset_err:
        adapter.verify_transaction(
            "sig_bad_asset",
            expected_destination="SolDest1111111111111111111111111111111111",
            expected_amount="10.00",
            asset_id="solana:BTC:mint",
        )
    assert asset_err.value.code == "UNSUPPORTED_ASSET"


def test_solana_adapter_detects_discrepancies_not_found_pending_and_failed():
    missing_adapter = SolanaAdapter(env="development", rpc_fetcher=lambda _s: None)
    r_missing = missing_adapter.verify_transaction(
        "sig_missing",
        expected_destination="SolDest",
        expected_amount="1.00",
        asset_id="solana:SOL:native",
    )
    assert r_missing.verified is False
    assert r_missing.discrepancy_detected is True
    assert r_missing.discrepancy_reason == "TX_NOT_FOUND"

    pending_adapter = SolanaAdapter(
        env="development", rpc_fetcher=lambda _s: {"slot": 10, "status": "pending"}
    )
    r_pending = pending_adapter.verify_transaction(
        "sig_pending",
        expected_destination="SolDest",
        expected_amount="1.00",
        asset_id="solana:SOL:native",
    )
    assert r_pending.verified is False
    assert r_pending.discrepancy_reason == "TX_PENDING"

    failed_adapter = SolanaAdapter(
        env="development",
        rpc_fetcher=lambda _s: {"slot": 11, "meta": {"err": {"InstructionError": [0, "Custom"]}}},
    )
    r_failed = failed_adapter.verify_transaction(
        "sig_failed",
        expected_destination="SolDest",
        expected_amount="1.00",
        asset_id="solana:SOL:native",
    )
    assert r_failed.verified is False
    assert r_failed.discrepancy_detected is True
    assert r_failed.discrepancy_reason == "TX_FAILED"

    mismatch_adapter = SolanaAdapter(
        env="development",
        usdc_mint="ExpectedMint",
        rpc_fetcher=lambda _s: {
            "slot": 200,
            "meta": {"err": None},
            "destination": "WrongDest",
            "source": "WrongSrc",
            "asset_symbol": "USDC",
            "mint": "WrongMint",
            "amount": "9.00",
        },
    )
    r_mismatch = mismatch_adapter.verify_transaction(
        "sig_mismatch",
        expected_destination="SolDest",
        expected_amount="10.00",
        asset_id="solana:USDC:mint",
        expected_source="ExpectedSrc",
    )
    assert r_mismatch.verified is False
    assert r_mismatch.discrepancy_detected is True
    reason = r_mismatch.discrepancy_reason or ""
    assert "ASSET_MISMATCH" in reason
    assert "DESTINATION_MISMATCH" in reason
    assert "SOURCE_MISMATCH" in reason
    assert "AMOUNT_MISMATCH" in reason


def test_enterprise_v1_solana_flow_without_breaking_xrpl_or_stellar():
    app = create_enterprise_v1_app(key_lookup=KEYS.get, clock_utc=lambda: FIXED_NOW)
    client = app.test_client()
    future = (FIXED_NOW + timedelta(hours=1)).isoformat()

    sol_body = {
        "network": "SOLANA",
        "asset": "SOL",
        "amount": "3.123456789",
        "internal_reference": "INV-SOL-001",
        "expires_at": future,
    }
    headers = _signed_headers(sol_body, "idem-sol-1")
    res_201 = client.post(
        "/v1/payment-requests", data=json.dumps(sol_body), headers=headers
    )
    assert res_201.status_code == 201
    created = res_201.get_json()["data"]
    assert created["network"] == "SOLANA"
    assert created["symbol"] == "SOL"
    assert created["asset_id"] == "solana:SOL:native"
    assert created["amount"] == "3.123456789"
    assert created["non_custodial"] is True

    # Replay idempotente -> 200 (headers HMAC/nonce frescos)
    res_200 = client.post(
        "/v1/payment-requests",
        data=json.dumps(sol_body),
        headers=_signed_headers(sol_body, "idem-sol-1"),
    )
    assert res_200.status_code == 200
    assert res_200.get_json()["data"]["id"] == created["id"]

    # Float rechazado -> 422 INVALID_AMOUNT
    bad_body = {**sol_body, "amount": 3.5}
    res_422 = client.post(
        "/v1/payment-requests",
        data=json.dumps(bad_body),
        headers=_signed_headers(bad_body, "idem-sol-bad"),
    )
    assert res_422.status_code == 422
    assert res_422.get_json()["error"]["code"] == "INVALID_AMOUNT"

    # XRPL y STELLAR siguen intactos
    for net, sym, amt, idem, expected_id in [
        ("XRPL", "XRP", "10.000000", "idem-xrp-still-ok", "xrpl:XRP:native"),
        ("STELLAR", "XLM", "10.1234567", "idem-xlm-still-ok", "stellar:XLM:native"),
    ]:
        b = {
            "network": net,
            "asset": sym,
            "amount": amt,
            "internal_reference": f"INV-{sym}",
            "expires_at": future,
        }
        r = client.post(
            "/v1/payment-requests",
            data=json.dumps(b),
            headers=_signed_headers(b, idem),
        )
        assert r.status_code == 201
        assert r.get_json()["data"]["asset_id"] == expected_id

    # Catálogo confirma decimales de Solana
    assert get_asset_spec("SOLANA", "SOL", require_active=True).decimals == 9
    assert get_asset_spec("SOLANA", "USDC", require_active=True).decimals == 6
