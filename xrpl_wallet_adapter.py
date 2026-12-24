"""Adaptador no custodial de wallet XRPL Testnet (sin almacenar claves privadas ni seeds)."""

from __future__ import annotations

import os
from typing import Callable

from xrpl.core.addresscodec import is_valid_classic_address

XRPL_WALLET_ALLOWED_ENVS: frozenset[str] = frozenset({"development", "sandbox"})


class XRPLWalletError(ValueError):
    """Error de dominio del adaptador de wallet XRPL Testnet."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class XRPLWalletAdapter:
    """Adaptador de conexión y verificación de firma de desafío para XRPL Testnet.

    - Estricto solo lectura / no custodial: nunca recibe, almacena ni usa seeds o claves privadas.
    - Bloquea `production` y `mainnet`.
    """

    network = "XRPL"
    provider_name = "xrpl-testnet-wallet"

    def __init__(
        self,
        *,
        env: str | None = None,
        signature_verifier: Callable[[str, str, str], bool] | None = None,
    ) -> None:
        resolved_env = (
            env if env is not None else os.environ.get("RIELX_ENV", "development")
        ).strip().lower()
        if resolved_env not in XRPL_WALLET_ALLOWED_ENVS:
            raise ValueError(
                f"XRPLWalletAdapter solo está permitido en development/sandbox, no en {resolved_env}"
            )
        self.env = resolved_env
        self._signature_verifier = signature_verifier
        self.connected_address: str | None = None

    def connect(self, address: str) -> str:
        if not isinstance(address, str) or not is_valid_classic_address(address.strip()):
            raise XRPLWalletError("INVALID_XRPL_ADDRESS", "Dirección clásica XRPL inválida")
        clean = address.strip()
        self.connected_address = clean
        return clean

    def disconnect(self) -> None:
        self.connected_address = None

    def verify_challenge_signature(
        self,
        *,
        address: str,
        message: str,
        signature: str,
    ) -> bool:
        if not isinstance(address, str) or not is_valid_classic_address(address.strip()):
            raise XRPLWalletError("INVALID_XRPL_ADDRESS", "Dirección clásica XRPL inválida")
        if not isinstance(message, str) or not message.strip():
            return False
        if not isinstance(signature, str) or not signature.strip():
            return False
        if self._signature_verifier is None:
            raise XRPLWalletError(
                "PROVIDER_UNAVAILABLE",
                "Verificador de firma XRPL no configurado",
            )
        try:
            return bool(
                self._signature_verifier(
                    address.strip(),
                    message,
                    signature.strip(),
                )
            )
        except XRPLWalletError:
            raise
        except Exception as exc:
            raise XRPLWalletError(
                "PROVIDER_ERROR",
                "Error verificando firma en proveedor XRPL Testnet",
            ) from exc
