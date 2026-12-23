"""Adaptador no custodial de Stellar Testnet desacoplado de DB y API."""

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

STELLAR_TESTNET_HORIZON = "https://horizon-testnet.stellar.org"
STELLAR_ALLOWED_ENVS: frozenset[str] = frozenset({"development", "sandbox"})


class StellarAdapterError(ValueError):
    """Error de dominio del adaptador Stellar Testnet."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _default_horizon_fetch(url: str) -> dict[str, Any] | None:
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise StellarAdapterError(
            "HORIZON_ERROR", f"Error HTTP {exc.code} consultando Horizon Testnet"
        ) from exc
    except Exception as exc:
        raise StellarAdapterError(
            "HORIZON_UNAVAILABLE", f"No fue posible consultar Horizon Testnet: {exc}"
        ) from exc


def _parse_exact_decimal(value: Any, label: str) -> Decimal:
    if isinstance(value, (float, bool)):
        raise StellarAdapterError(
            "INVALID_AMOUNT", f"No se permiten valores float/bool en {label}"
        )
    if isinstance(value, Decimal):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return Decimal(value.strip())
        except InvalidOperation as exc:
            raise StellarAdapterError(
                "INVALID_AMOUNT", f"Importe decimal inválido en {label}: {value}"
            ) from exc
    raise StellarAdapterError(
        "INVALID_AMOUNT", f"Importe requerido como Decimal o string en {label}"
    )


class StellarAdapter:
    """Adaptador Stellar Testnet alineado con BlockchainAdapterProtocol.

    - Exclusivo para entornos `development` y `sandbox` (rechaza Mainnet/production).
    - No custodial: nunca recibe, almacena ni firma con claves privadas.
    - Montos validados estrictamente como Decimal/string exacto (7 decimales máx.).
    """

    network = "STELLAR"

    def __init__(
        self,
        *,
        env: str | None = None,
        horizon_url: str = STELLAR_TESTNET_HORIZON,
        usdc_issuer: str | None = None,
        http_fetcher: Callable[[str], dict[str, Any] | None] | None = None,
    ) -> None:
        resolved_env = (
            env if env is not None else os.environ.get("RIELX_ENV", "development")
        ).strip().lower()
        if resolved_env not in STELLAR_ALLOWED_ENVS:
            raise ValueError(
                f"StellarAdapter solo está permitido en development/sandbox, no en {resolved_env}"
            )

        norm_url = horizon_url.strip().rstrip("/")
        if "horizon.stellar.org" in norm_url and "testnet" not in norm_url:
            raise ValueError(
                "Stellar Mainnet no está permitido en esta fase; use Horizon Testnet"
            )

        self.env = resolved_env
        self.horizon_url = norm_url
        self.usdc_issuer = (
            usdc_issuer
            if usdc_issuer is not None
            else os.environ.get("STELLAR_USDC_ISSUER")
        )
        self._fetch = http_fetcher if http_fetcher is not None else _default_horizon_fetch

    def _resolve_asset_symbol(self, asset_id: str) -> str:
        mapping = {
            "stellar:XLM:native": "XLM",
            "stellar:USDC:issuer": "USDC",
        }
        symbol = mapping.get(asset_id)
        if symbol is None:
            raise StellarAdapterError(
                "UNSUPPORTED_ASSET", f"asset_id no soportado en Stellar: {asset_id}"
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
            raise StellarAdapterError("INVALID_TX_HASH", "tx_hash requerido")
        norm_hash = tx_hash.strip()

        symbol = self._resolve_asset_symbol(asset_id)
        try:
            spec = get_asset_spec(self.network, symbol, require_active=True)
            expected_dec = validate_amount(expected_amount, spec)
        except AssetCatalogError as exc:
            raise StellarAdapterError(exc.code, exc.message) from exc

        tx_data = self._fetch(f"{self.horizon_url}/transactions/{norm_hash}")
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
                        provider_name="horizon-testnet",
                        verified=False,
                        tx_hash=norm_hash,
                        raw_status="NOT_FOUND",
                    ),
                ),
            )

        successful = tx_data.get("successful")
        ledger = tx_data.get("ledger")
        if successful is None:
            return MultiProviderVerificationResult(
                verified=False,
                tx_hash=norm_hash,
                network=self.network,
                asset_id=asset_id,
                discrepancy_detected=False,
                discrepancy_reason="TX_PENDING",
                provider_results=(
                    ProviderVerification(
                        provider_name="horizon-testnet",
                        verified=False,
                        tx_hash=norm_hash,
                        ledger_index=ledger,
                        raw_status="PENDING",
                    ),
                ),
            )

        if successful is not True:
            return MultiProviderVerificationResult(
                verified=False,
                tx_hash=norm_hash,
                network=self.network,
                asset_id=asset_id,
                discrepancy_detected=True,
                discrepancy_reason="TX_FAILED",
                provider_results=(
                    ProviderVerification(
                        provider_name="horizon-testnet",
                        verified=False,
                        tx_hash=norm_hash,
                        ledger_index=ledger,
                        raw_status="FAILED",
                    ),
                ),
            )

        destination = tx_data.get("destination")
        source = tx_data.get("source_account")
        tx_asset_code = tx_data.get("asset_code", "XLM")
        tx_asset_type = tx_data.get("asset_type", "native")
        tx_asset_issuer = tx_data.get("asset_issuer")
        raw_amount = tx_data.get("amount")

        actual_dec = _parse_exact_decimal(raw_amount, "tx.amount")

        if symbol == "XLM":
            asset_ok = tx_asset_type == "native"
        else:
            issuer_ok = (
                self.usdc_issuer is None or tx_asset_issuer == self.usdc_issuer
            )
            asset_ok = tx_asset_code == "USDC" and issuer_ok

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
                        provider_name="horizon-testnet",
                        verified=True,
                        tx_hash=norm_hash,
                        delivered_amount=str(actual_dec),
                        ledger_index=ledger,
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
                    provider_name="horizon-testnet",
                    verified=False,
                    tx_hash=norm_hash,
                    delivered_amount=str(actual_dec),
                    ledger_index=ledger,
                    raw_status="MISMATCH",
                ),
            ),
        )
