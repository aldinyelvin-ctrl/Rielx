"""Contrato extensible de adaptador blockchain desacoplado de DB y API."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol, runtime_checkable


@dataclass(frozen=True)
class ProviderVerification:
    provider_name: str
    verified: bool
    tx_hash: str
    delivered_amount: str | None = None
    ledger_index: int | None = None
    raw_status: str | None = None


@dataclass(frozen=True)
class MultiProviderVerificationResult:
    verified: bool
    tx_hash: str
    network: str
    asset_id: str
    discrepancy_detected: bool = False
    discrepancy_reason: str | None = None
    provider_results: tuple[ProviderVerification, ...] = field(default_factory=tuple)


@runtime_checkable
class BlockchainAdapterProtocol(Protocol):
    """Interfaz común para adaptadores de red (XRPL hoy; Stellar/otros a futuro)."""

    network: str

    def verify_transaction(
        self,
        tx_hash: str,
        *,
        expected_destination: str,
        expected_amount: str,
        asset_id: str,
        expected_source: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> MultiProviderVerificationResult:
        ...
