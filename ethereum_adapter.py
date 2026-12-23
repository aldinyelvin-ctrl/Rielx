"""Adaptador no custodial de Ethereum Sepolia Testnet desacoplado de DB y API."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from decimal import Decimal, InvalidOperation
from typing import Any, Callable

from asset_catalog import AssetCatalogError, get_asset_spec, validate_amount
from blockchain_adapter_contract import (
    MultiProviderVerificationResult,
    ProviderVerification,
)

ETHEREUM_SEPOLIA_RPC = "https://rpc.sepolia.org"
ETHEREUM_SEPOLIA_CHAIN_ID = 11155111
ETHEREUM_ALLOWED_ENVS: frozenset[str] = frozenset({"development", "sandbox"})


class EthereumAdapterError(ValueError):
    """Error de dominio del adaptador Ethereum Sepolia."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _default_rpc_fetch(rpc_url: str, tx_hash: str) -> dict[str, Any] | None:
    payload = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "eth_getTransactionReceipt",
            "params": [tx_hash],
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        rpc_url,
        data=payload,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise EthereumAdapterError(
            "RPC_ERROR", f"Error HTTP {exc.code} consultando Ethereum Sepolia"
        ) from exc
    except Exception as exc:
        raise EthereumAdapterError(
            "RPC_UNAVAILABLE", f"No fue posible consultar Ethereum Sepolia: {exc}"
        ) from exc
    return body.get("result")


def _parse_exact_decimal(value: Any, label: str) -> Decimal:
    if isinstance(value, (float, bool)):
        raise EthereumAdapterError(
            "INVALID_AMOUNT", f"No se permiten valores float/bool en {label}"
        )
    if isinstance(value, Decimal):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return Decimal(value.strip())
        except InvalidOperation as exc:
            raise EthereumAdapterError(
                "INVALID_AMOUNT", f"Importe decimal inválido en {label}: {value}"
            ) from exc
    raise EthereumAdapterError(
        "INVALID_AMOUNT", f"Importe requerido como Decimal o string en {label}"
    )


class EthereumAdapter:
    """Adaptador Ethereum Sepolia alineado con BlockchainAdapterProtocol.

    - Exclusivo para entornos `development` y `sandbox` (rechaza Mainnet, production y chain_id 1).
    - No custodial: nunca recibe, almacena ni firma con claves privadas.
    - Montos validados estrictamente como Decimal/string exacto (ETH: 18 dec, USDC: 6 dec).
    """

    network = "ETHEREUM"

    def __init__(
        self,
        *,
        env: str | None = None,
        chain_id: int = ETHEREUM_SEPOLIA_CHAIN_ID,
        rpc_url: str = ETHEREUM_SEPOLIA_RPC,
        usdc_contract: str | None = None,
        rpc_fetcher: Callable[[str], dict[str, Any] | None] | None = None,
    ) -> None:
        resolved_env = (
            env if env is not None else os.environ.get("RIELX_ENV", "development")
        ).strip().lower()
        if resolved_env not in ETHEREUM_ALLOWED_ENVS:
            raise ValueError(
                f"EthereumAdapter solo está permitido en development/sandbox, no en {resolved_env}"
            )

        if chain_id == 1:
            raise ValueError(
                "Ethereum Mainnet (chain_id=1) no está permitido; use Sepolia (11155111)"
            )

        norm_url = rpc_url.strip().rstrip("/")
        lower_url = norm_url.lower()
        if "mainnet" in lower_url or "cloudflare-eth.com" in lower_url:
            raise ValueError(
                "Ethereum Mainnet RPC no está permitido en esta fase; use Sepolia"
            )

        self.env = resolved_env
        self.chain_id = chain_id
        self.rpc_url = norm_url
        self.usdc_contract = (
            usdc_contract
            if usdc_contract is not None
            else os.environ.get("ETHEREUM_USDC_CONTRACT")
        )
        self._fetch = (
            rpc_fetcher
            if rpc_fetcher is not None
            else (lambda tx: _default_rpc_fetch(self.rpc_url, tx))
        )

    def _resolve_asset_symbol(self, asset_id: str) -> str:
        mapping = {
            "ethereum:ETH:native": "ETH",
            "ethereum:USDC:contract": "USDC",
        }
        symbol = mapping.get(asset_id)
        if symbol is None:
            raise EthereumAdapterError(
                "UNSUPPORTED_ASSET", f"asset_id no soportado en Ethereum: {asset_id}"
            )
        return symbol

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
        if not isinstance(tx_hash, str) or not tx_hash.strip():
            raise EthereumAdapterError("INVALID_TX_HASH", "tx_hash requerido")
        norm_hash = tx_hash.strip()

        symbol = self._resolve_asset_symbol(asset_id)
        try:
            spec = get_asset_spec(self.network, symbol, require_active=True)
            expected_dec = validate_amount(expected_amount, spec)
        except AssetCatalogError as exc:
            raise EthereumAdapterError(exc.code, exc.message) from exc

        tx_data = self._fetch(norm_hash)
        if tx_data is None:
            return MultiProviderVerificationResult(
                verified=False,
                tx_hash=norm_hash,
                network=self.network,
                asset_id=asset_id,
                discrepancy_detected=True,
                discrepancy_reason="TX_NOT_FOUND",
                provider_results=(
                    ProviderVerification(
                        provider_name="ethereum-sepolia",
                        verified=False,
                        tx_hash=norm_hash,
                        raw_status="NOT_FOUND",
                    ),
                ),
            )

        block_number = tx_data.get("blockNumber")
        status = tx_data.get("status")
        if status == "pending" or status is None:
            return MultiProviderVerificationResult(
                verified=False,
                tx_hash=norm_hash,
                network=self.network,
                asset_id=asset_id,
                discrepancy_detected=False,
                discrepancy_reason="TX_PENDING",
                provider_results=(
                    ProviderVerification(
                        provider_name="ethereum-sepolia",
                        verified=False,
                        tx_hash=norm_hash,
                        ledger_index=block_number,
                        raw_status="PENDING",
                    ),
                ),
            )

        if status in ("0x0", 0, False, "failed"):
            return MultiProviderVerificationResult(
                verified=False,
                tx_hash=norm_hash,
                network=self.network,
                asset_id=asset_id,
                discrepancy_detected=True,
                discrepancy_reason="TX_FAILED",
                provider_results=(
                    ProviderVerification(
                        provider_name="ethereum-sepolia",
                        verified=False,
                        tx_hash=norm_hash,
                        ledger_index=block_number,
                        raw_status="FAILED",
                    ),
                ),
            )

        destination = tx_data.get("to")
        source = tx_data.get("from")
        tx_symbol = tx_data.get("asset_symbol", "ETH")
        tx_contract = tx_data.get("contract")
        raw_amount = tx_data.get("amount")

        actual_dec = _parse_exact_decimal(raw_amount, "tx.amount")

        if symbol == "ETH":
            asset_ok = tx_symbol == "ETH" and tx_contract is None
        else:
            contract_ok = (
                self.usdc_contract is None
                or (
                    isinstance(tx_contract, str)
                    and tx_contract.lower() == self.usdc_contract.lower()
                )
            )
            asset_ok = tx_symbol == "USDC" and contract_ok

        dest_ok = (
            isinstance(destination, str)
            and destination.lower() == expected_destination.lower()
        )
        source_ok = expected_source is None or (
            isinstance(source, str) and source.lower() == expected_source.lower()
        )
        amount_ok = actual_dec == expected_dec

        if asset_ok and dest_ok and source_ok and amount_ok:
            return MultiProviderVerificationResult(
                verified=True,
                tx_hash=norm_hash,
                network=self.network,
                asset_id=asset_id,
                discrepancy_detected=False,
                provider_results=(
                    ProviderVerification(
                        provider_name="ethereum-sepolia",
                        verified=True,
                        tx_hash=norm_hash,
                        delivered_amount=str(actual_dec),
                        ledger_index=block_number,
                        raw_status="SUCCESS",
                    ),
                ),
            )

        reasons: list[str] = []
        if not asset_ok:
            reasons.append("ASSET_MISMATCH")
        if not dest_ok:
            reasons.append("DESTINATION_MISMATCH")
        if not source_ok:
            reasons.append("SOURCE_MISMATCH")
        if not amount_ok:
            reasons.append("AMOUNT_MISMATCH")

        return MultiProviderVerificationResult(
            verified=False,
            tx_hash=norm_hash,
            network=self.network,
            asset_id=asset_id,
            discrepancy_detected=True,
            discrepancy_reason=",".join(reasons),
            provider_results=(
                ProviderVerification(
                    provider_name="ethereum-sepolia",
                    verified=False,
                    tx_hash=norm_hash,
                    delivered_amount=str(actual_dec),
                    ledger_index=block_number,
                    raw_status="MISMATCH",
                ),
            ),
        )
