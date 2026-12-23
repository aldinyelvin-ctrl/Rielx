"""Motor-independent storage contract and domain exceptions for Rielx."""

from __future__ import annotations

from typing import Any, Protocol, runtime_checkable


class StorageError(Exception):
    """Base exception for storage-layer failures."""


class StorageUnavailableError(StorageError):
    """Raised when the storage backend is unavailable, locked, or timed out."""


class StorageConflictError(StorageError):
    """Raised on uniqueness, lease, or fencing-token conflicts."""


class StorageIntegrityError(StorageError):
    """Raised on schema, foreign-key, or check-constraint violations."""


@runtime_checkable
class PaymentStoreProtocol(Protocol):
    """Minimum storage contract required by the Rielx payment API."""

    def create_delivery(
        self,
        tx_hash: str,
        request_id: str,
        resource_id: str,
    ) -> dict[str, Any]:
        ...

    def claim_delivery(
        self,
        tx_hash: str,
        worker_id: str,
        now_ms: int | None = None,
        lease_duration_ms: int = 30_000,
    ) -> dict[str, Any] | None:
        ...

    def complete_delivery_with_lease(
        self,
        tx_hash: str,
        worker_id: str,
        fencing_token: int,
        response_data: dict[str, Any],
        now_ms: int | None = None,
    ) -> bool:
        ...

    def get_delivery(self, tx_hash: str) -> dict[str, Any] | None:
        ...

    def get_delivery_events(self, tx_hash: str) -> list[dict[str, Any]]:
        ...
