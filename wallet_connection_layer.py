"""Capa común no custodial de conexión de wallets, desafíos anti-replay y sesiones."""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Protocol, runtime_checkable

ALLOWED_WALLET_NETWORKS: frozenset[str] = frozenset({"XRPL", "STELLAR", "SOLANA", "ETHEREUM"})
DEFAULT_CHALLENGE_TTL_SECONDS = 120


class WalletLayerError(PermissionError):
    """Error de dominio de la capa de conexión de wallets."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class WalletChallenge:
    challenge_id: str
    nonce: str
    tenant_id: str
    address: str
    network: str
    message: str
    expires_at: datetime


@dataclass(frozen=True)
class WalletSession:
    session_id: str
    tenant_id: str
    provider: str
    address: str
    network: str
    created_at: datetime
    revoked_at: datetime | None = None


@runtime_checkable
class WalletAdapterProtocol(Protocol):
    """Interfaz común no custodial para adaptadores de wallet (sin seeds ni claves privadas)."""

    network: str
    provider_name: str

    def connect(self, address: str) -> str:
        ...

    def disconnect(self) -> None:
        ...

    def verify_challenge_signature(
        self,
        *,
        address: str,
        message: str,
        signature: str,
    ) -> bool:
        ...


@runtime_checkable
class WalletStoreProtocol(Protocol):
    def save_challenge(self, challenge: WalletChallenge) -> None:
        ...

    def consume_challenge(
        self,
        *,
        challenge_id: str,
        tenant_id: str,
        address: str,
        network: str,
    ) -> WalletChallenge | None:
        ...

    def save_session(self, session: WalletSession) -> None:
        ...

    def get_active_session(
        self,
        session_id: str,
        *,
        tenant_id: str,
        address: str,
        network: str,
    ) -> WalletSession | None:
        ...

    def revoke_session(self, session_id: str, *, tenant_id: str) -> bool:
        ...


class WalletConnectionManager:
    """Gestiona desafíos (expiración + anti-replay), sesiones, revocación y cambios de cuenta/red."""

    def __init__(
        self,
        *,
        adapters: dict[str, WalletAdapterProtocol] | None = None,
        store: WalletStoreProtocol | None = None,
        clock_utc: Callable[[], datetime] | None = None,
    ) -> None:
        self._adapters: dict[str, WalletAdapterProtocol] = {}
        if adapters:
            for key, adapter in adapters.items():
                self.register_adapter(key, adapter)
        self._store = store
        self._clock = clock_utc or (lambda: datetime.now(timezone.utc))
        self._challenges: dict[str, tuple[WalletChallenge, bool]] = {}
        self._sessions: dict[str, WalletSession] = {}

    def register_adapter(self, network: str, adapter: WalletAdapterProtocol) -> None:
        norm = (network or "").strip().upper()
        if norm not in ALLOWED_WALLET_NETWORKS:
            raise ValueError(f"Red no soportada para wallet: {network}")
        self._adapters[norm] = adapter

    def _get_adapter(self, network: str) -> WalletAdapterProtocol:
        norm = (network or "").strip().upper()
        adapter = self._adapters.get(norm)
        if adapter is None:
            raise WalletLayerError("UNSUPPORTED_NETWORK", f"Sin adaptador de wallet para {norm}")
        return adapter

    def issue_challenge(
        self,
        *,
        tenant_id: str,
        address: str,
        network: str,
        ttl_seconds: int = DEFAULT_CHALLENGE_TTL_SECONDS,
    ) -> WalletChallenge:
        if not tenant_id or not tenant_id.strip():
            raise ValueError("tenant_id requerido")
        if not address or not address.strip():
            raise ValueError("address requerida")
        norm_net = (network or "").strip().upper()
        self._get_adapter(norm_net)

        now = self._clock()
        nonce = secrets.token_hex(16)
        cid = f"wch_{secrets.token_hex(12)}"
        expires_at = now + timedelta(seconds=max(1, min(int(ttl_seconds), 600)))
        message = f"RIELX_AUTH|{tenant_id.strip()}|{norm_net}|{address.strip()}|{nonce}"
        challenge = WalletChallenge(
            challenge_id=cid,
            nonce=nonce,
            tenant_id=tenant_id.strip(),
            address=address.strip(),
            network=norm_net,
            message=message,
            expires_at=expires_at,
        )
        if self._store is not None:
            self._store.save_challenge(challenge)
        else:
            self._challenges[cid] = (challenge, False)
        return challenge

    def verify_and_connect(
        self,
        *,
        challenge_id: str,
        tenant_id: str,
        address: str,
        network: str,
        signature: str,
    ) -> WalletSession:
        norm_net = (network or "").strip().upper()
        clean_tenant = tenant_id.strip()
        clean_addr = address.strip()

        if self._store is not None:
            ch = self._store.consume_challenge(
                challenge_id=challenge_id,
                tenant_id=clean_tenant,
                address=clean_addr,
                network=norm_net,
            )
            if ch is None:
                raise WalletLayerError(
                    "CHALLENGE_INVALID_OR_REPLAYED",
                    "Desafío inexistente, expirado, de otro contexto o ya utilizado",
                )
        else:
            entry = self._challenges.get(challenge_id)
            if entry is None:
                raise WalletLayerError("CHALLENGE_NOT_FOUND", "Desafío no encontrado")
            ch, used = entry
            if used:
                raise WalletLayerError("CHALLENGE_REPLAYED", "Desafío ya utilizado")
            if ch.expires_at <= self._clock():
                raise WalletLayerError("CHALLENGE_EXPIRED", "Desafío expirado")
            if (
                ch.tenant_id != clean_tenant
                or ch.address != clean_addr
                or ch.network != norm_net
            ):
                raise WalletLayerError("CONTEXT_MISMATCH", "Contexto de desafío no coincide")

        adapter = self._get_adapter(norm_net)
        verified = adapter.verify_challenge_signature(
            address=clean_addr,
            message=ch.message,
            signature=(signature or "").strip(),
        )
        if not verified:
            raise WalletLayerError("INVALID_SIGNATURE", "Firma de desafío inválida")

        if self._store is None:
            # Marcar como consumido (anti-replay de un solo uso).
            self._challenges[challenge_id] = (ch, True)

        connected_addr = adapter.connect(clean_addr)
        session = WalletSession(
            session_id=f"ws_{secrets.token_hex(12)}",
            tenant_id=ch.tenant_id,
            provider=adapter.provider_name,
            address=connected_addr,
            network=norm_net,
            created_at=self._clock(),
        )
        if self._store is not None:
            self._store.save_session(session)
        else:
            self._sessions[session.session_id] = session
        return session

    def get_active_session(
        self,
        session_id: str,
        *,
        tenant_id: str,
        address: str,
        network: str,
    ) -> WalletSession | None:
        if self._store is not None:
            return self._store.get_active_session(
                session_id,
                tenant_id=tenant_id.strip(),
                address=address.strip(),
                network=(network or "").strip().upper(),
            )
        session = self._sessions.get(session_id)
        if session is None or session.revoked_at is not None:
            return None
        if session.tenant_id != tenant_id.strip():
            return None
        # Cambio de cuenta o red invalida la sesión activa.
        if session.address != address.strip() or session.network != (network or "").strip().upper():
            return None
        return session

    def revoke_session(self, session_id: str, *, tenant_id: str) -> bool:
        if self._store is not None:
            revoked = self._store.revoke_session(session_id, tenant_id=tenant_id.strip())
            if revoked:
                for adapter in self._adapters.values():
                    adapter.disconnect()
            return revoked
        session = self._sessions.get(session_id)
        if session is None or session.tenant_id != tenant_id.strip():
            return False
        if session.revoked_at is not None:
            return False
        revoked_sess = WalletSession(
            session_id=session.session_id,
            tenant_id=session.tenant_id,
            provider=session.provider,
            address=session.address,
            network=session.network,
            created_at=session.created_at,
            revoked_at=self._clock(),
        )
        self._sessions[session_id] = revoked_sess
        adapter = self._adapters.get(session.network)
        if adapter is not None:
            adapter.disconnect()
        return True

    def purge_expired_challenges(self, *, now_utc: datetime | None = None) -> int:
        """Elimina desafíos expirados en memoria o delega al store si implementa purga."""
        ref = now_utc if now_utc is not None else self._clock()
        if self._store is not None:
            purge_fn = getattr(self._store, "purge_expired_challenges", None)
            if callable(purge_fn):
                return int(purge_fn(now_utc=ref))
            return 0
        expired_ids = [cid for cid, (ch, _) in self._challenges.items() if ch.expires_at <= ref]
        for cid in expired_ids:
            del self._challenges[cid]
        return len(expired_ids)
