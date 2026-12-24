"""Pruebas PR 1: doble proveedor XRPL, consenso Decimal, lag/timeout y discrepancias."""

from __future__ import annotations

import pytest

from blockchain_adapter_contract import (
    BlockchainAdapterProtocol,
    ProviderVerification,
)
from xrpl_adapter import (
    XRPLJsonRpcProvider,
    XRPLMultiProviderAdapter,
    build_xrpl_multiprovider_from_env,
)

TX_HASH = "A" * 64
DEST = "rPT1Sjq2YGrBMTttX4GZHjKu9dyfzbpAYe"
SRC = "rHb9CJAWyB4rj91VRWn96DkukG4bwdtyTh"
ISSUER = "rN7n7otQDd6FczFgLdSqtcsAUxDkw6fzRH"


def _xrp_tx(
    *,
    validated: bool = True,
    tx_hash: str = TX_HASH,
    tx_type: str = "Payment",
    tx_result: str = "tesSUCCESS",
    flags: int = 0,
    destination: str = DEST,
    source: str = SRC,
    amount_drops: str = "10000000",
    delivered_drops: str = "10000000",
    ledger_index: int = 1001,
) -> dict:
    return {
        "validated": validated,
        "hash": tx_hash,
        "ledger_index": ledger_index,
        "meta": {
            "TransactionResult": tx_result,
            "delivered_amount": delivered_drops,
        },
        "tx_json": {
            "TransactionType": tx_type,
            "Flags": flags,
            "Account": source,
            "Destination": destination,
            "Amount": amount_drops,
        },
    }


def _rlusd_tx(
    *,
    value: str = "25.50",
    delivered_value: str = "25.50",
    issuer: str = ISSUER,
    currency_hex: str = "524C555344000000000000000000000000000000",
    flags: int = 0,
) -> dict:
    return {
        "validated": True,
        "hash": TX_HASH,
        "ledger_index": 2002,
        "meta": {
            "TransactionResult": "tesSUCCESS",
            "delivered_amount": {
                "currency": currency_hex,
                "issuer": issuer,
                "value": delivered_value,
            },
        },
        "tx_json": {
            "TransactionType": "Payment",
            "Flags": flags,
            "Account": SRC,
            "Destination": DEST,
            "Amount": {
                "currency": currency_hex,
                "issuer": issuer,
                "value": value,
            },
        },
    }


def test_blocks_mainnet_and_production_env():
    for bad_url in (
        "https://xrplcluster.com",
        "https://s1.ripple.com:51234",
        "https://s2.ripple.com:51234",
        "https://xrpl.ws",
    ):
        with pytest.raises(ValueError, match="Mainnet"):
            XRPLJsonRpcProvider(provider_name="p1", rpc_url=bad_url, env="sandbox")

    with pytest.raises(ValueError, match="development/sandbox"):
        XRPLJsonRpcProvider(
            provider_name="p1",
            rpc_url="https://s.altnet.rippletest.net:51234",
            env="production",
        )


def test_dual_provider_consensus_and_exact_decimal_normalization():
    p1 = XRPLJsonRpcProvider(
        provider_name="primary",
        rpc_url="https://s.altnet.rippletest.net:51234",
        env="sandbox",
        tx_fetcher=lambda _h: _xrp_tx(ledger_index=1001),
    )
    p2 = XRPLJsonRpcProvider(
        provider_name="secondary",
        rpc_url="https://testnet.xrpl-labs.example",
        env="sandbox",
        tx_fetcher=lambda _h: _xrp_tx(ledger_index=1002),
    )
    adapter = XRPLMultiProviderAdapter(primary_provider=p1, secondary_provider=p2)
    assert isinstance(adapter, BlockchainAdapterProtocol)

    res = adapter.verify_transaction(
        TX_HASH,
        expected_destination=DEST,
        expected_amount="10.000000",
        asset_id="xrpl:XRP:native",
        expected_source=SRC,
    )
    assert res.verified is True
    assert res.discrepancy_detected is False
    assert res.discrepancy_reason is None
    assert len(res.provider_results) == 2

    # Diferencia de formato string ("10.00" vs "10.000000") NO debe causar discrepancia
    class _FmtProvider:
        def __init__(self, name: str, amt: str):
            self.provider_name = name
            self._amt = amt

        def check_tx(self, tx_hash, **_kwargs):
            return ProviderVerification(
                provider_name=self.provider_name,
                verified=True,
                tx_hash=tx_hash,
                delivered_amount=self._amt,
                ledger_index=500,
                raw_status="SUCCESS",
            )

    res_fmt = XRPLMultiProviderAdapter(
        _FmtProvider("p1", "10.00"),
        _FmtProvider("p2", "10.000000"),
    ).verify_transaction(
        TX_HASH,
        expected_destination=DEST,
        expected_amount="10",
        asset_id="xrpl:XRP:native",
    )
    assert res_fmt.verified is True
    assert res_fmt.discrepancy_detected is False


def test_rlusd_issued_currency_consensus_and_float_rejection():
    p1 = XRPLJsonRpcProvider(
        provider_name="p1",
        env="development",
        tx_fetcher=lambda _h: _rlusd_tx(),
        issuers={"RLUSD": ISSUER},
    )
    p2 = XRPLJsonRpcProvider(
        provider_name="p2",
        env="development",
        tx_fetcher=lambda _h: _rlusd_tx(value="25.5", delivered_value="25.5000"),
        issuers={"RLUSD": ISSUER},
    )
    adapter = XRPLMultiProviderAdapter(p1, p2)

    res = adapter.verify_transaction(
        TX_HASH,
        expected_destination=DEST,
        expected_amount="25.50",
        asset_id="xrpl:RLUSD:issuer",
    )
    assert res.verified is True
    assert res.discrepancy_detected is False

    with pytest.raises(ValueError, match="Decimal"):
        p1.check_tx(
            TX_HASH,
            expected_destination=DEST,
            expected_amount=25.5,  # type: ignore[arg-type]
            asset_id="xrpl:RLUSD:issuer",
        )


def test_single_provider_only_never_verifies():
    p1 = XRPLJsonRpcProvider(
        provider_name="only",
        env="sandbox",
        tx_fetcher=lambda _h: _xrp_tx(),
    )
    res = XRPLMultiProviderAdapter(p1, secondary_provider=None).verify_transaction(
        TX_HASH,
        expected_destination=DEST,
        expected_amount="10.00",
        asset_id="xrpl:XRP:native",
    )
    assert res.verified is False
    assert res.discrepancy_detected is True
    assert res.discrepancy_reason == "SINGLE_PROVIDER_ONLY"


def test_lag_and_timeout_return_pending_without_false_discrepancy():
    p_ok = XRPLJsonRpcProvider(
        provider_name="ok",
        env="sandbox",
        tx_fetcher=lambda _h: _xrp_tx(),
    )
    p_lag = XRPLJsonRpcProvider(
        provider_name="lag",
        env="sandbox",
        tx_fetcher=lambda _h: _xrp_tx(validated=False),
    )
    res_lag = XRPLMultiProviderAdapter(p_ok, p_lag).verify_transaction(
        TX_HASH,
        expected_destination=DEST,
        expected_amount="10.00",
        asset_id="xrpl:XRP:native",
    )
    assert res_lag.verified is False
    assert res_lag.discrepancy_detected is False
    assert res_lag.discrepancy_reason == "TX_PENDING"

    def _boom(_h):
        raise TimeoutError("rpc timeout")

    p_timeout = XRPLJsonRpcProvider(
        provider_name="timeout",
        env="sandbox",
        tx_fetcher=_boom,
    )
    res_to = XRPLMultiProviderAdapter(p_ok, p_timeout).verify_transaction(
        TX_HASH,
        expected_destination=DEST,
        expected_amount="10.00",
        asset_id="xrpl:XRP:native",
    )
    assert res_to.verified is False
    assert res_to.discrepancy_detected is False
    assert res_to.discrepancy_reason == "PROVIDER_UNAVAILABLE"


def test_partial_payment_rejected_as_discrepancy():
    partial_flag = 0x00020000
    p1 = XRPLJsonRpcProvider(
        provider_name="p1",
        env="sandbox",
        tx_fetcher=lambda _h: _xrp_tx(flags=partial_flag),
    )
    p2 = XRPLJsonRpcProvider(
        provider_name="p2",
        env="sandbox",
        tx_fetcher=lambda _h: _xrp_tx(flags=partial_flag),
    )
    res = XRPLMultiProviderAdapter(p1, p2).verify_transaction(
        TX_HASH,
        expected_destination=DEST,
        expected_amount="10.00",
        asset_id="xrpl:XRP:native",
    )
    assert res.verified is False
    assert res.discrepancy_detected is True
    assert res.discrepancy_reason == "PARTIAL_PAYMENT"


def test_mismatches_provider_conflict_and_not_found():
    # Ambos reportan AMOUNT_MISMATCH
    p1_short = XRPLJsonRpcProvider(
        provider_name="p1",
        env="sandbox",
        tx_fetcher=lambda _h: _xrp_tx(delivered_drops="9000000"),
    )
    p2_short = XRPLJsonRpcProvider(
        provider_name="p2",
        env="sandbox",
        tx_fetcher=lambda _h: _xrp_tx(delivered_drops="9000000"),
    )
    res_short = XRPLMultiProviderAdapter(p1_short, p2_short).verify_transaction(
        TX_HASH,
        expected_destination=DEST,
        expected_amount="10.00",
        asset_id="xrpl:XRP:native",
    )
    assert res_short.verified is False
    assert res_short.discrepancy_detected is True
    assert res_short.discrepancy_reason == "AMOUNT_MISMATCH"

    # Conflicto entre proveedores (1 ok vs 1 monto distinto)
    p_ok = XRPLJsonRpcProvider(
        provider_name="p_ok",
        env="sandbox",
        tx_fetcher=lambda _h: _xrp_tx(delivered_drops="10000000"),
    )
    res_conflict = XRPLMultiProviderAdapter(p_ok, p2_short).verify_transaction(
        TX_HASH,
        expected_destination=DEST,
        expected_amount="10.00",
        asset_id="xrpl:XRP:native",
    )
    assert res_conflict.verified is False
    assert res_conflict.discrepancy_detected is True
    assert res_conflict.discrepancy_reason == "PROVIDER_DISCREPANCY"

    # Ambos reportan DESTINATION_MISMATCH
    p1_dest = XRPLJsonRpcProvider(
        provider_name="p1",
        env="sandbox",
        tx_fetcher=lambda _h: _xrp_tx(destination=SRC),
    )
    p2_dest = XRPLJsonRpcProvider(
        provider_name="p2",
        env="sandbox",
        tx_fetcher=lambda _h: _xrp_tx(destination=SRC),
    )
    res_dest = XRPLMultiProviderAdapter(p1_dest, p2_dest).verify_transaction(
        TX_HASH,
        expected_destination=DEST,
        expected_amount="10.00",
        asset_id="xrpl:XRP:native",
    )
    assert res_dest.discrepancy_detected is True
    assert res_dest.discrepancy_reason == "DESTINATION_MISMATCH"

    # Ambos reportan NOT_FOUND -> TX_NOT_FOUND
    p1_miss = XRPLJsonRpcProvider(provider_name="p1", env="sandbox", tx_fetcher=lambda _h: None)
    p2_miss = XRPLJsonRpcProvider(provider_name="p2", env="sandbox", tx_fetcher=lambda _h: None)
    res_miss = XRPLMultiProviderAdapter(p1_miss, p2_miss).verify_transaction(
        TX_HASH,
        expected_destination=DEST,
        expected_amount="10.00",
        asset_id="xrpl:XRP:native",
    )
    assert res_miss.verified is False
    assert res_miss.discrepancy_detected is True
    assert res_miss.discrepancy_reason == "TX_NOT_FOUND"


def test_build_xrpl_multiprovider_from_env(monkeypatch):
    monkeypatch.delenv("RIELX_XRPL_RPC_PRIMARY_URL", raising=False)
    monkeypatch.delenv("RIELX_XRPL_RPC_SECONDARY_URL", raising=False)
    assert build_xrpl_multiprovider_from_env(env="sandbox") is None

    monkeypatch.setenv("RIELX_XRPL_RPC_PRIMARY_URL", "https://s.altnet.rippletest.net:51234")
    single = build_xrpl_multiprovider_from_env(env="sandbox")
    assert isinstance(single, XRPLMultiProviderAdapter)
    assert single._secondary is None

    monkeypatch.setenv("RIELX_XRPL_RPC_SECONDARY_URL", "https://testnet.example.local:51234")
    dual = build_xrpl_multiprovider_from_env(env="sandbox")
    assert isinstance(dual, XRPLMultiProviderAdapter)
    assert dual._secondary is not None
