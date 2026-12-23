"""Pruebas del catálogo canónico de activos y contrato de adaptador blockchain."""

from decimal import Decimal
import pytest

from asset_catalog import (
    AssetCatalogError,
    get_asset_spec,
    list_assets,
    validate_amount,
)
from blockchain_adapter_contract import (
    BlockchainAdapterProtocol,
    MultiProviderVerificationResult,
    ProviderVerification,
)


def test_all_four_networks_active_in_testnets():
    active = list_assets(active_only=True)
    assert len(active) == 9
    assert {item.network for item in active} == {"XRPL", "STELLAR", "SOLANA", "ETHEREUM"}
    assert {item.symbol for item in active if item.network == "XRPL"} == {"XRP", "RLUSD", "USDC"}
    assert {item.symbol for item in active if item.network == "STELLAR"} == {"XLM", "USDC"}
    assert {item.symbol for item in active if item.network == "SOLANA"} == {"SOL", "USDC"}
    assert {item.symbol for item in active if item.network == "ETHEREUM"} == {"ETH", "USDC"}


def test_planned_networks_and_assets_rejected_when_require_active():
    with pytest.raises(AssetCatalogError) as exc_info:
        get_asset_spec("BITCOIN", "BTC", require_active=True)
    assert exc_info.value.code == "UNSUPPORTED_NETWORK"

    eth_rlusd = get_asset_spec("ETHEREUM", "RLUSD", require_active=False)
    assert eth_rlusd.status == "PLANNED"

    eth_usdc = get_asset_spec("ETHEREUM", "USDC", require_active=True)
    assert eth_usdc.status == "ACTIVE"
    assert eth_usdc.decimals == 6

    solana_usdc = get_asset_spec("SOLANA", "USDC", require_active=True)
    assert solana_usdc.status == "ACTIVE"
    assert solana_usdc.decimals == 6

    stellar_usdc = get_asset_spec("STELLAR", "USDC", require_active=True)
    assert stellar_usdc.status == "ACTIVE"
    assert stellar_usdc.decimals == 7


def test_unsupported_asset_raises_domain_error():
    with pytest.raises(AssetCatalogError) as exc_info:
        get_asset_spec("XRPL", "BTC")
    assert exc_info.value.code == "UNSUPPORTED_ASSET"


def test_validate_amount_accepts_decimal_and_string_rejects_float():
    xrp = get_asset_spec("XRPL", "XRP")
    assert validate_amount("10.123456", xrp) == Decimal("10.123456")
    assert validate_amount(Decimal("5.00"), xrp) == Decimal("5.00")

    with pytest.raises(AssetCatalogError) as float_err:
        validate_amount(10.5, xrp)  # type: ignore[arg-type]
    assert float_err.value.code == "INVALID_AMOUNT"

    with pytest.raises(AssetCatalogError) as prec_err:
        validate_amount("1.1234567", xrp)
    assert prec_err.value.code == "INVALID_AMOUNT"


def test_blockchain_adapter_protocol_compliance():
    class DummyXRPLAdapter:
        network = "XRPL"

        def verify_transaction(
            self,
            tx_hash: str,
            *,
            expected_destination: str,
            expected_amount: str,
            asset_id: str,
            expected_source: str | None = None,
            metadata=None,
        ) -> MultiProviderVerificationResult:
            return MultiProviderVerificationResult(
                verified=True,
                tx_hash=tx_hash,
                network=self.network,
                asset_id=asset_id,
                provider_results=(
                    ProviderVerification("primary", True, tx_hash, expected_amount, 100),
                    ProviderVerification("secondary", True, tx_hash, expected_amount, 100),
                ),
            )

    adapter = DummyXRPLAdapter()
    assert isinstance(adapter, BlockchainAdapterProtocol)
    res = adapter.verify_transaction(
        "A" * 64,
        expected_destination="rDest",
        expected_amount="10.00",
        asset_id="xrpl:XRP:native",
    )
    assert res.verified is True
    assert res.discrepancy_detected is False
