"""Motor de conciliación de solo lectura para Rielx."""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Literal, Sequence

DiscrepancyStatus = Literal["OPEN", "UNDER_REVIEW", "RESOLVED", "REJECTED"]


@dataclass(frozen=True)
class Discrepancy:
    id: str
    type: str
    description: str
    related_payment_id: str | None
    related_request_id: str | None
    evidence: dict[str, Any]
    status: DiscrepancyStatus = "OPEN"


@dataclass(frozen=True)
class ReconciliationRun:
    run_id: str
    discrepancies: tuple[Discrepancy, ...]
    checked_payments: int
    checked_requests: int


def run_reconciliation(
    *,
    detected_payments: Sequence[dict[str, Any]],
    verified_payments: Sequence[dict[str, Any]],
    payment_requests: Sequence[dict[str, Any]],
    internal_records: Sequence[dict[str, Any]],
    notifications: Sequence[dict[str, Any]],
) -> ReconciliationRun:
    """Compara fuentes sin mutar pagos, comisiones ni registros contables."""
    discrepancies: list[Discrepancy] = []

    verified_ids = {p.get("tx_hash") for p in verified_payments}
    request_ids = {r.get("id") for r in payment_requests}
    internal_txs = {r.get("tx_hash") for r in internal_records}
    notified_txs = {n.get("tx_hash") for n in notifications}

    for payment in detected_payments:
        tx_hash = payment.get("tx_hash")
        req_id = payment.get("request_id")

        if tx_hash not in verified_ids:
            discrepancies.append(
                Discrepancy(
                    id=f"disc_{uuid.uuid4().hex[:12]}",
                    type="UNVERIFIED_DETECTED",
                    description="Pago detectado aún no verificado",
                    related_payment_id=tx_hash,
                    related_request_id=req_id,
                    evidence={"tx_hash": tx_hash},
                )
            )

        if not req_id or req_id not in request_ids:
            discrepancies.append(
                Discrepancy(
                    id=f"disc_{uuid.uuid4().hex[:12]}",
                    type="UNASSOCIATED_PAYMENT",
                    description="Pago sin solicitud asociada",
                    related_payment_id=tx_hash,
                    related_request_id=req_id,
                    evidence={"tx_hash": tx_hash, "request_id": req_id},
                )
            )

        if tx_hash not in internal_txs:
            discrepancies.append(
                Discrepancy(
                    id=f"disc_{uuid.uuid4().hex[:12]}",
                    type="MISSING_INTERNAL_RECORD",
                    description="Pago sin registro interno",
                    related_payment_id=tx_hash,
                    related_request_id=req_id,
                    evidence={"tx_hash": tx_hash},
                )
            )

        if tx_hash in verified_ids and tx_hash not in notified_txs:
            discrepancies.append(
                Discrepancy(
                    id=f"disc_{uuid.uuid4().hex[:12]}",
                    type="MISSING_NOTIFICATION",
                    description="Pago verificado sin notificación registrada",
                    related_payment_id=tx_hash,
                    related_request_id=req_id,
                    evidence={"tx_hash": tx_hash},
                )
            )

    return ReconciliationRun(
        run_id=f"rec_{uuid.uuid4().hex[:16]}",
        discrepancies=tuple(discrepancies),
        checked_payments=len(detected_payments),
        checked_requests=len(payment_requests),
    )
