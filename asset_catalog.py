"""Catálogo canónico de redes y activos admitidos en Rielx."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Literal

AssetStatus = Literal["ACTIVE", "PLANNED"]


class AssetCatalogError(ValueError):
    """Error de dominio para red, activo o importe no válido."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class AssetSpec:
    asset_id: str
    network: str
    symbol: str
    issuer_or_contract: str | None
    decimals: int
    status: AssetStatus
    iso20022_compatible: bool = True
    end_to_end_ref_field: str = "end_to_end_id"


_ASSET_CATALOG: tuple[AssetSpec, ...] = (
    # Fase 1: XRPL (única red activa)
    AssetSpec(
        asset_id="xrpl:XRP:native",
        network="XRPL",
        symbol="XRP",
        issuer_or_contract=None,
        decimals=6,
        status="ACTIVE",
    ),
    AssetSpec(
        asset_id="xrpl:RLUSD:issuer",
        network="XRPL",
        symbol="RLUSD",
        issuer_or_contract="XRPL_RLUSD_ISSUER",
        decimals=6,
        status="ACTIVE",
    ),
    AssetSpec(
        asset_id="xrpl:USDC:issuer",
        network="XRPL",
        symbol="USDC",
        issuer_or_contract="XRPL_USDC_ISSUER",
        decimals=6,
        status="ACTIVE",
    ),
    # Fase 2: Stellar Testnet (activa en development/sandbox)
    AssetSpec(
        asset_id="stellar:XLM:native",
        network="STELLAR",
        symbol="XLM",
        issuer_or_contract=None,
        decimals=7,
        status="ACTIVE",
    ),
    AssetSpec(
        asset_id="stellar:USDC:issuer",
        network="STELLAR",
        symbol="USDC",
        issuer_or_contract="STELLAR_USDC_ISSUER",
        decimals=7,
        status="ACTIVE",
    ),
    # Fase 3: Ethereum Sepolia Testnet (activa en development/sandbox)
    AssetSpec(
        asset_id="ethereum:ETH:native",
        network="ETHEREUM",
        symbol="ETH",
        issuer_or_contract=None,
        decimals=18,
        status="ACTIVE",
    ),
    AssetSpec(
        asset_id="ethereum:RLUSD:erc20",
        network="ETHEREUM",
        symbol="RLUSD",
        issuer_or_contract="ETHEREUM_RLUSD_CONTRACT",
        decimals=6,
        status="PLANNED",
    ),
    AssetSpec(
        asset_id="ethereum:USDC:contract",
        network="ETHEREUM",
        symbol="USDC",
        issuer_or_contract="ETHEREUM_USDC_CONTRACT",
        decimals=6,
        status="ACTIVE",
    ),
    # Fase 4: Solana Devnet (activa en development/sandbox)
    AssetSpec(
        asset_id="solana:SOL:native",
        network="SOLANA",
        symbol="SOL",
        issuer_or_contract=None,
        decimals=9,
        status="ACTIVE",
    ),
    AssetSpec(
        asset_id="solana:USDC:mint",
        network="SOLANA",
        symbol="USDC",
        issuer_or_contract="SOLANA_USDC_MINT",
        decimals=6,
        status="ACTIVE",
    ),
)


def list_assets(*, network: str | None = None, active_only: bool = False) -> list[AssetSpec]:
    items = list(_ASSET_CATALOG)
    if network is not None:
        norm_net = network.strip().upper()
        items = [item for item in items if item.network == norm_net]
    if active_only:
        items = [item for item in items if item.status == "ACTIVE"]
    return items


def get_asset_spec(network: str, symbol: str, *, require_active: bool = True) -> AssetSpec:
    if not isinstance(network, str) or not network.strip():
        raise AssetCatalogError("UNSUPPORTED_NETWORK", "Red no especificada")
    if not isinstance(symbol, str) or not symbol.strip():
        raise AssetCatalogError("UNSUPPORTED_ASSET", "Activo no especificado")

    norm_net = network.strip().upper()
    norm_sym = symbol.strip().upper()

    network_assets = [item for item in _ASSET_CATALOG if item.network == norm_net]
    if not network_assets:
        raise AssetCatalogError("UNSUPPORTED_NETWORK", f"Red no admitida: {network}")

    if require_active and not any(item.status == "ACTIVE" for item in network_assets):
        raise AssetCatalogError(
            "UNSUPPORTED_NETWORK",
            f"Red aún no activa en esta fase: {network}",
        )

    for item in network_assets:
        if item.symbol == norm_sym:
            if require_active and item.status != "ACTIVE":
                raise AssetCatalogError(
                    "UNSUPPORTED_ASSET",
                    f"Activo aún no activo: {symbol} en {network}",
                )
            return item

    raise AssetCatalogError("UNSUPPORTED_ASSET", f"Activo no admitido: {symbol} en {network}")


def validate_amount(amount: Decimal | str, asset: AssetSpec) -> Decimal:
    """Valida un importe como Decimal/string exacto (nunca float) y respeta precisión."""
    if isinstance(amount, float) or isinstance(amount, bool):
        raise AssetCatalogError("INVALID_AMOUNT", "No se permiten valores float o bool")
    if isinstance(amount, Decimal):
        dec = amount
    elif isinstance(amount, str) and amount.strip():
        try:
            dec = Decimal(amount.strip())
        except InvalidOperation as exc:
            raise AssetCatalogError("INVALID_AMOUNT", f"Importe inválido: {amount}") from exc
    else:
        raise AssetCatalogError("INVALID_AMOUNT", "Importe debe ser Decimal o string")

    if not dec.is_finite() or dec <= 0:
        raise AssetCatalogError("INVALID_AMOUNT", "El importe debe ser positivo y finito")

    exponent = dec.as_tuple().exponent
    if isinstance(exponent, int) and exponent < -asset.decimals:
        raise AssetCatalogError(
            "INVALID_AMOUNT",
            f"Precisión excede {asset.decimals} decimales para {asset.symbol}",
        )
    return dec
