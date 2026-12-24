"""Pruebas PR 13: consenso Stellar, Decimal exacto y discrepancias vs pendiente.

NOTA: `stellar_adapter.py` real hoy consulta 1 solo proveedor HTTP Horizon Testnet.
Las pruebas de consenso de doble proveedor / XDR usan un fake local explícito.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from blockchain_adapter_contract import MultiProviderVerificationResult, ProviderVerification
from stellar_adapter import StellarAdapter, StellarAdapterError


def _stellar_consensus(p1: ProviderVerification, p2: ProviderVerification) -> MultiProviderVerificationResult:
    """Fake local de la regla objetivo de doble proveedor Stellar."""
    if p1.verified and p2.verified:
        if Decimal(p1.delivered_amount) == Decimal(p2.delivered_amount):
            return MultiProviderVerificationResult(
                verified=True,
                tx_hash=p1.tx_hash,
                network="STELLAR",
                asset_id="stellar:XLM:native",
                discrepancy_detected=False,
                provider_results=(p1, p2),
            )
        return MultiProviderVerificationResult(
            verified=False,
            tx_hash=p1.tx_hash,
            network="STELLAR",
            asset_id="stellar:XLM:native",
            discrepancy_detected=True,
            discrepancy_reason="PROVIDER_DISCREPANCY",
            provider_results=(p1, p2),
        )
    if "PENDING" in (p1.raw_status, p2.raw_status):
        return MultiProviderVerificationResult(
            verified=False,
            tx_hash=p1.tx_hash,
            network="STELLAR",
            asset_id="stellar:XLM:native",
            discrepancy_detected=False,
            discrepancy_reason="TX_PENDING",
            provider_results=(p1, p2),
        )
    return MultiProviderVerificationResult(
        verified=False,
        tx_hash=p1.tx_hash,
        network="STELLAR",
        asset_id="stellar:XLM:native",
        discrepancy_detected=True,
        discrepancy_reason="AMOUNT_MISMATCH",
        provider_results=(p1, p2),
    )


def test_stellar_real_adapter_decimal_pending_and_mismatch():
    adapter = StellarAdapter(
        env="sandbox",
        http_fetcher=lambda _url: {
            "successful": True,
            "ledger": 123,
            "destination": "GDEST",
            "source_account": "GSRC",
            "asset_type": "native",
            "amount": "15.1234567",
        },
    )
    ok = adapter.verify_transaction(
        "tx_xlm_ok",
        expected_destination="GDEST",
        expected_amount="15.1234567",
        asset_id="stellar:XLM:native",
    )
    assert ok.verified is True
    assert ok.provider_results[0].delivered_amount == "15.1234567"

    with pytest.raises(StellarAdapterError):
        adapter.verify_transaction(
            "tx_xlm_float",
            expected_destination="GDEST",
            expected_amount=15.12,  # type: ignore[arg-type]
            asset_id="stellar:XLM:native",
        )

    pending_adapter = StellarAdapter(
        env="sandbox",
        http_fetcher=lambda _url: {"successful": None, "ledger": 124},
    )
    pend = pending_adapter.verify_transaction(
        "tx_xlm_pend",
        expected_destination="GDEST",
        expected_amount="15.0000000",
        asset_id="stellar:XLM:native",
    )
    assert pend.verified is False
    assert pend.discrepancy_detected is False
    assert pend.discrepancy_reason == "TX_PENDING"


def test_stellar_dual_provider_consensus_and_discrepancy_vs_pending():
    p1 = ProviderVerification("horizon-1", True, "tx_s", "10.00", 100, "SUCCESS")
    p2 = ProviderVerification("horizon-2", True, "tx_s", "10.0000000", 101, "SUCCESS")
    assert _stellar_consensus(p1, p2).verified is True

    p_lag = ProviderVerification("horizon-2", False, "tx_s", None, None, "PENDING")
    res_pend = _stellar_consensus(p1, p_lag)
    assert res_pend.verified is False
    assert res_pend.discrepancy_detected is False
    assert res_pend.discrepancy_reason == "TX_PENDING"

    p_bad = ProviderVerification("horizon-2", True, "tx_s", "9.9999999", 101, "SUCCESS")
    res_disc = _stellar_consensus(p1, p_bad)
    assert res_disc.verified is False
    assert res_disc.discrepancy_detected is True
    assert res_disc.discrepancy_reason == "PROVIDER_DISCREPANCY"
