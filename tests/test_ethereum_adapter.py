"""Pruebas del adaptador Ethereum Sepolia y su integración con API Enterprise V1."""

from datetime import datetime, timedelta, timezone
import json
import time
import uuid

import pytest

from asset_catalog import get_asset_spec
from blockchain_adapter_contract import BlockchainAdapterProtocol
from dev_server import create_dev_app
from enterprise_auth import ApiKeyRecord, compute_hmac_signature
from ethereum_adapter import EthereumAdapter, EthereumAdapterError

KEY_ID = "key_eth_dev"
SECRET = "secret_eth_dev_only"


def _lookup(key_id: str):
    if key_id == KEY_ID:
        return ApiKeyRecord(KEY_ID, SECRET, "DEVELOPER", "tenant_local_dev")
    return None


def _signed_headers(method: str, path: str, body: dict, idem_key: str | None = None) -> dict[str, str]:
    raw = json.dumps(body).encode("utf-8")
    ts = str(int(time.time()))
    nonce = f"n_{uuid.uuid4().hex}"
    sig = compute_hmac_signature(SECRET, ts, method, path, raw, nonce=nonce)
    headers = {
        "Content-Type": "application/json",
        "X-Rielx-Key": KEY_ID,
        "X-Rielx-Timestamp": ts,
        "X-Rielx-Nonce": nonce,
        "X-Rielx-Signature": sig,
    }
    if idem_key:
        headers["Idempotency-Key"] = idem_key
    return headers


def test_ethereum_adapter_blocks_production_mainnet_and_chain_id_1():
    with pytest.raises(ValueError, match="solo está permitido en development/sandbox"):
        EthereumAdapter(env="production")

    with pytest.raises(ValueError, match="solo está permitido en development/sandbox"):
        EthereumAdapter(env="mainnet")

    with pytest.raises(ValueError, match="chain_id=1"):
        EthereumAdapter(env="sandbox", chain_id=1)

    with pytest.raises(ValueError, match="Mainnet RPC no está permitido"):
        EthereumAdapter(env="sandbox", rpc_url="https://eth-mainnet.g.alchemy.com/v2/demo")


def test_ethereum_adapter_protocol_and_decimal_validation():
    adapter = EthereumAdapter(
        env="sandbox",
        usdc_contract="0x1c7D4B196Cb0C7B01d743Fbc6116a902379C7238",
        rpc_fetcher=lambda _tx: {
            "blockNumber": 7000001,
            "status": "0x1",
            "to": "0xDest000000000000000000000000000000000001",
            "from": "0xSrc0000000000000000000000000000000000001",
            "asset_symbol": "ETH",
            "contract": None,
            "amount": "0.123456789012345678",
        },
    )
    assert isinstance(adapter, BlockchainAdapterProtocol)

    ok_res = adapter.verify_transaction(
        "0x" + "a" * 64,
        expected_destination="0xdest000000000000000000000000000000000001",
        expected_amount="0.123456789012345678",
        asset_id="ethereum:ETH:native",
    )
    assert ok_res.verified is True
    assert ok_res.discrepancy_detected is False
    assert ok_res.provider_results[0].delivered_amount == "0.123456789012345678"

    # Float rechazado
    with pytest.raises(EthereumAdapterError) as float_err:
        adapter.verify_transaction(
            "0x" + "b" * 64,
            expected_destination="0xdest000000000000000000000000000000000001",
            expected_amount=0.25,  # type: ignore[arg-type]
            asset_id="ethereum:ETH:native",
        )
    assert float_err.value.code == "INVALID_AMOUNT"

    # USDC > 6 decimales rechazado
    with pytest.raises(EthereumAdapterError) as prec_err:
        adapter.verify_transaction(
            "0x" + "c" * 64,
            expected_destination="0xdest000000000000000000000000000000000001",
            expected_amount="1.1234567",
            asset_id="ethereum:USDC:contract",
        )
    assert prec_err.value.code == "INVALID_AMOUNT"

    # Activo no soportado
    with pytest.raises(EthereumAdapterError) as asset_err:
        adapter.verify_transaction(
            "0x" + "d" * 64,
            expected_destination="0xdest000000000000000000000000000000000001",
            expected_amount="10.00",
            asset_id="ethereum:WBTC:contract",
        )
    assert asset_err.value.code == "UNSUPPORTED_ASSET"


def test_ethereum_adapter_detects_discrepancies_not_found_pending_and_failed():
    missing = EthereumAdapter(env="development", rpc_fetcher=lambda _t: None)
    r_miss = missing.verify_transaction(
        "0x1",
        expected_destination="0xDest",
        expected_amount="1.00",
        asset_id="ethereum:ETH:native",
    )
    assert r_miss.verified is False
    assert r_miss.discrepancy_detected is True
    assert r_miss.discrepancy_reason == "TX_NOT_FOUND"

    pending = EthereumAdapter(
        env="development", rpc_fetcher=lambda _t: {"blockNumber": None, "status": "pending"}
    )
    r_pend = pending.verify_transaction(
        "0x2",
        expected_destination="0xDest",
        expected_amount="1.00",
        asset_id="ethereum:ETH:native",
    )
    assert r_pend.verified is False
    assert r_pend.discrepancy_reason == "TX_PENDING"

    failed = EthereumAdapter(
        env="development", rpc_fetcher=lambda _t: {"blockNumber": 12, "status": "0x0"}
    )
    r_fail = failed.verify_transaction(
        "0x3",
        expected_destination="0xDest",
        expected_amount="1.00",
        asset_id="ethereum:ETH:native",
    )
    assert r_fail.verified is False
    assert r_fail.discrepancy_detected is True
    assert r_fail.discrepancy_reason == "TX_FAILED"

    mismatch = EthereumAdapter(
        env="development",
        usdc_contract="0xExpectedContract",
        rpc_fetcher=lambda _t: {
            "blockNumber": 99,
            "status": "0x1",
            "to": "0xWrongDest",
            "from": "0xWrongSrc",
            "asset_symbol": "USDC",
            "contract": "0xWrongContract",
            "amount": "9.00",
        },
    )
    r_mis = mismatch.verify_transaction(
        "0x4",
        expected_destination="0xDest",
        expected_amount="10.00",
        asset_id="ethereum:USDC:contract",
        expected_source="0xExpectedSrc",
    )
    assert r_mis.verified is False
    assert r_mis.discrepancy_detected is True
    reason = r_mis.discrepancy_reason or ""
    assert "ASSET_MISMATCH" in reason
    assert "DESTINATION_MISMATCH" in reason
    assert "SOURCE_MISMATCH" in reason
    assert "AMOUNT_MISMATCH" in reason


def test_dev_server_ethereum_create_and_verify_flow():
    eth_adapter = EthereumAdapter(
        env="sandbox",
        rpc_fetcher=lambda _tx: {
            "blockNumber": 7000100,
            "status": "0x1",
            "to": "0xDestEth",
            "from": "0xSrcEth",
            "asset_symbol": "ETH",
            "contract": None,
            "amount": "0.500000000000000000",
        },
    )
    app = create_dev_app(
        env="sandbox",
        key_lookup=_lookup,
        adapters={"ETHEREUM": eth_adapter},
    )
    client = app.test_client()
    future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()

    eth_body = {
        "network": "ETHEREUM",
        "asset": "ETH",
        "amount": "0.500000000000000000",
        "internal_reference": "INV-ETH-001",
        "expires_at": future,
    }
    headers = _signed_headers("POST", "/v1/payment-requests", eth_body, "idem-eth-1")
    r_201 = client.post("/v1/payment-requests", data=json.dumps(eth_body), headers=headers)
    assert r_201.status_code == 201
    created = r_201.get_json()["data"]
    assert created["asset_id"] == "ethereum:ETH:native"
    e2e = created["end_to_end_id"]

    # Replay idempotente -> 200 (headers HMAC/nonce frescos)
    r_200 = client.post(
        "/v1/payment-requests",
        data=json.dumps(eth_body),
        headers=_signed_headers("POST", "/v1/payment-requests", eth_body, "idem-eth-1"),
    )
    assert r_200.status_code == 200
    assert r_200.get_json()["data"]["id"] == created["id"]

    # Float rechazado -> 422
    bad_body = {**eth_body, "amount": 0.5}
    r_422 = client.post(
        "/v1/payment-requests",
        data=json.dumps(bad_body),
        headers=_signed_headers("POST", "/v1/payment-requests", bad_body, "idem-eth-bad"),
    )
    assert r_422.status_code == 422
    assert r_422.get_json()["error"]["code"] == "INVALID_AMOUNT"

    # Verificar -> VERIFIED
    v_path = f"/v1/payment-requests/{e2e}/verify"
    v_body = {"tx_hash": "0x" + "e" * 64, "destination": "0xDestEth"}
    r_ver = client.post(
        v_path,
        data=json.dumps(v_body),
        headers=_signed_headers("POST", v_path, v_body),
    )
    assert r_ver.status_code == 200
    assert r_ver.get_json()["data"]["status"] == "VERIFIED"
    assert r_ver.get_json()["data"]["verification"]["delivered_amount"] == "0.500000000000000000"

    # Catálogo confirma decimales de Ethereum
    assert get_asset_spec("ETHEREUM", "ETH", require_active=True).decimals == 18
    assert get_asset_spec("ETHEREUM", "USDC", require_active=True).decimals == 6
