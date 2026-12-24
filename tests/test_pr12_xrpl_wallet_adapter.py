"""Pruebas PR 12: adaptador de wallet XRPL Testnet (con fakes locales).

NOTA: el adaptador de sesión/firma de wallet XRPL aún no existe en producción;
este archivo usa mocks locales y valida también el bloqueo de Mainnet de `xrpl_adapter.py`.
"""

from __future__ import annotations

import pytest

from xrpl_adapter import XRPLJsonRpcProvider


class _FakeXRPLWalletAdapter:
    """Fake local de conexión/desconexión y verificación de firma de desafío XRPL."""

    def __init__(self, *, provider_online: bool = True, signature_valid: bool = True):
        self._online = provider_online
        self._sig_valid = signature_valid
        self.connected_account: str | None = None

    def connect(self, address: str) -> str:
        if not self._online:
            raise ConnectionError("XRPL_PROVIDER_UNAVAILABLE")
        if not address.startswith("r"):
            raise ValueError("INVALID_XRPL_ADDRESS")
        self.connected_account = address
        return address

    def disconnect(self) -> None:
        self.connected_account = None

    def verify_challenge_signature(self, *, address: str, challenge: str, signature: str) -> bool:
        if not self._online:
            raise ConnectionError("XRPL_PROVIDER_UNAVAILABLE")
        if self.connected_account != address:
            return False
        return bool(challenge and signature and self._sig_valid)


def test_xrpl_wallet_connect_disconnect_and_challenge_verification():
    adapter = _FakeXRPLWalletAdapter(provider_online=True, signature_valid=True)
    assert adapter.connect("rPT1Sjq2YGrBMTttX4GZHjKu9dyfzbpAYe").startswith("r")
    assert (
        adapter.verify_challenge_signature(
            address="rPT1Sjq2YGrBMTttX4GZHjKu9dyfzbpAYe",
            challenge="ch_123",
            signature="sig_ok",
        )
        is True
    )
    assert (
        adapter.verify_challenge_signature(
            address="rOtherAccount",
            challenge="ch_123",
            signature="sig_ok",
        )
        is False
    )
    adapter.disconnect()
    assert adapter.connected_account is None


def test_xrpl_wallet_provider_errors_and_mainnet_guard():
    down = _FakeXRPLWalletAdapter(provider_online=False)
    with pytest.raises(ConnectionError, match="XRPL_PROVIDER_UNAVAILABLE"):
        down.connect("rPT1Sjq2YGrBMTttX4GZHjKu9dyfzbpAYe")

    with pytest.raises(ValueError, match="INVALID_XRPL_ADDRESS"):
        _FakeXRPLWalletAdapter().connect("0xNotXRPL")

    # Regla real de producción en xrpl_adapter.py: Mainnet bloqueado en sandbox
    with pytest.raises(ValueError, match="Mainnet"):
        XRPLJsonRpcProvider(
            provider_name="p_mainnet",
            rpc_url="https://xrplcluster.com",
            env="sandbox",
        )
