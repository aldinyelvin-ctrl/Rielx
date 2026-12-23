"""Adaptador no custodial de Solana Devnet desacoplado de DB y API."""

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

SOLANA_DEVNET_RPC = "https://api.devnet.solana.com"
SOLANA_ALLOWED_ENVS: frozenset[str] = frozenset({"development", "sandbox"})


class SolanaAdapterError(ValueError):
    """Error de dominio del adaptador Solana Devnet."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _default_rpc_fetch(rpc_url: str, tx_signature: str) -> dict[str, Any] | None:
    payload = json.dumps(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getTransaction",
            "params": [tx_signature, {"encoding": "jsonParsed", "commitment": "finalized"}],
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
        raise SolanaAdapterError(
            "RPC_ERROR", f"Error HTTP {exc.code} consultando Solana Devnet"
        ) from exc
    except Exception as exc:
        raise SolanaAdapterError(
            "RPC_UNAVAILABLE", f"No fue posible consultar Solana Devnet: {exc}"
        ) from exc
    return body.get("result")


def _parse_exact_decimal(value: Any, label: str) -> Decimal:
    if isinstance(value, (float, bool)):
        raise SolanaAdapterError(
            "INVALID_AMOUNT", f"No se permiten valores float/bool en {label}"
        )
    if isinstance(value, Decimal):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return Decimal(value.strip())
        except InvalidOperation as exc:
            raise SolanaAdapterError(
                "INVALID_AMOUNT", f"Importe decimal inválido en {label}: {value}"
            ) from exc
    raise SolanaAdapterError(
        "INVALID_AMOUNT", f"Importe requerido como Decimal o string en {label}"
    )


class SolanaAdapter:
    """Adaptador Solana Devnet alineado con BlockchainAdapterProtocol.

    - Exclusivo para entornos `development` y `sandbox` (rechaza Mainnet/mainnet-beta/production).
    - No custodial: nunca recibe, almacena ni firma con claves privadas.
    - Montos validados estrictamente como Decimal/string exacto (SOL: 9 dec, USDC: 6 dec).
    """

    network = "SOLANA"

    def __init__(
        self,
        *,
        env: str | None = None,
        rpc_url: str = SOLANA_DEVNET_RPC,
        usdc_mint: str | None = None,
        rpc_fetcher: Callable[[str], dict[str, Any] | None] | None = None,
    ) -> None:
        resolved_env = (
            env if env is not None else os.environ.get("RIELX_ENV", "development")
        ).strip().lower()
        if resolved_env not in SOLANA_ALLOWED_ENVS:
            raise ValueError(
                f"SolanaAdapter solo está permitido en development/sandbox, no en {resolved_env}"
            )

        norm_url = rpc_url.strip().rstrip("/")
        if "mainnet-beta.solana.com" in norm_url or "mainnet" in norm_url.lower():
            raise ValueError(
                "Solana Mainnet no está permitido en esta fase; use Devnet"
            )

        self.env = resolved_env
        self.rpc_url = norm_url
        self.usdc_mint = (
            usdc_mint
            if usdc_mint is not None
            else os.environ.get("SOLANA_USDC_MINT")
        )
        self._fetch = (
            rpc_fetcher
            if rpc_fetcher is not None
            else (lambda sig: _default_rpc_fetch(self.rpc_url, sig))
        )

    def _resolve_asset_symbol(self, asset_id: str) -> str:
        mapping = {
            "solana:SOL:native": "SOL",
            "solana:USDC:mint": "USDC",
        }
        symbol = mapping.get(asset_id)
        if symbol is None:
            raise SolanaAdapterError(
                "UNSUPPORTED_ASSET", f"asset_id no soportado en Solana: {asset_id}"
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
            raise SolanaAdapterError("INVALID_TX_HASH", "tx_hash requerido")
        norm_hash = tx_hash.strip()

        symbol = self._resolve_asset_symbol(asset_id)
        try:
            spec = get_asset_spec(self.network, symbol, require_active=True)
            expected_dec = validate_amount(expected_amount, spec)
        except AssetCatalogError as exc:
            raise SolanaAdapterError(exc.code, exc.message) from exc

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
                        provider_name="solana-devnet",
                        verified=False,
                        tx_hash=norm_hash,
                        raw_status="NOT_FOUND",
                    ),
                ),
            )

        slot = tx_data.get("slot")
        status = tx_data.get("status")
        if status == "pending":
            return MultiProviderVerificationResult(
                verified=False,
                tx_hash=norm_hash,
                network=self.network,
                asset_id=asset_id,
                discrepancy_detected=False,
                discrepancy_reason="TX_PENDING",
                provider_results=(
                    ProviderVerification(
                        provider_name="solana-devnet",
                        verified=False,
                        tx_hash=norm_hash,
                        ledger_index=slot,
                        raw_status="PENDING",
                    ),
                ),
            )

        meta = tx_data.get("meta")
        has_err = (isinstance(meta, dict) and meta.get("err") is not None) or status == "failed"
        if has_err:
            return MultiProviderVerificationResult(
                verified=False,
                tx_hash=norm_hash,
                network=self.network,
                asset_id=asset_id,
                discrepancy_detected=True,
                discrepancy_reason="TX_FAILED",
                provider_results=(
                    ProviderVerification(
                        provider_name="solana-devnet",
                        verified=False,
                        tx_hash=norm_hash,
                        ledger_index=slot,
                        raw_status="FAILED",
                    ),
                ),
            )

        destination = tx_data.get("destination")
        source = tx_data.get("source")
        tx_symbol = tx_data.get("asset_symbol", "SOL")
        tx_mint = tx_data.get("mint")
        raw_amount = tx_data.get("amount")

        actual_dec = _parse_exact_decimal(raw_amount, "tx.amount")

        if symbol == "SOL":
            asset_ok = tx_symbol == "SOL" and tx_mint is None
        else:
            mint_ok = self.usdc_mint is None or tx_mint == self.usdc_mint
            asset_ok = tx_symbol == "USDC" and mint_ok

        dest_ok = destination == expected_destination
        source_ok = expected_source is None or source == expected_source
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
                        provider_name="solana-devnet",
                        verified=True,
                        tx_hash=norm_hash,
                        delivered_amount=str(actual_dec),
                        ledger_index=slot,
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
                    provider_name="solana-devnet",
                    verified=False,
                    tx_hash=norm_hash,
                    delivered_amount=str(actual_dec),
                    ledger_index=slot,
                    raw_status="MISMATCH",
                ),
            ),
        )
