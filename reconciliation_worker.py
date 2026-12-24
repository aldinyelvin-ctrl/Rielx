"""Runner CLI periódico/one-shot de conciliación en modo estricto de solo lectura."""

from __future__ import annotations

import logging
import os
import signal
import threading
import uuid
from typing import Any, Callable

from db_pool import create_connection_pool
from enterprise_v1_store import PostgresEnterpriseStore
from phase6_postgres_stores import PostgresReconciliationStore, PostgresWebhookStore
from reconciliation_engine import ReconciliationRun, run_reconciliation

logger = logging.getLogger(__name__)


class ReconciliationWorker:
    """Ejecuta `run_reconciliation(...)` por tenant en lotes acotados sin mutar pagos."""

    def __init__(
        self,
        *,
        tenant_id: str,
        enterprise_store: Any,
        webhook_store: Any,
        recon_store: Any,
        batch_size: int = 100,
        poll_seconds: float = 60.0,
        detected_payments_loader: Callable[[str, int], list[dict[str, Any]]] | None = None,
        verified_payments_loader: Callable[[str, int], list[dict[str, Any]]] | None = None,
        internal_records_loader: Callable[[str, int], list[dict[str, Any]]] | None = None,
        stop_event: threading.Event | None = None,
    ) -> None:
        if not isinstance(tenant_id, str) or not tenant_id.strip():
            raise ValueError("tenant_id es obligatorio para ejecutar conciliación")
        self.tenant_id = tenant_id.strip()
        self._enterprise_store = enterprise_store
        self._webhook_store = webhook_store
        self._recon_store = recon_store
        self.batch_size = max(1, min(int(batch_size), 500))
        self.poll_seconds = max(0.05, float(poll_seconds))
        self._detected_loader = detected_payments_loader
        self._verified_loader = verified_payments_loader
        self._internal_loader = internal_records_loader
        self.stop_event = stop_event if stop_event is not None else threading.Event()

    def _load_inputs(self, *, cursor: str | None = None) -> dict[str, Any]:
        next_cursor: str | None = None
        join_fn = getattr(self._recon_store, "list_payment_requests_with_verification", None)
        if callable(join_fn):
            requests, next_cursor = join_fn(
                self.tenant_id,
                cursor=cursor,
                limit=self.batch_size,
            )
            requests = list(requests)
        else:
            requests = list(
                self._enterprise_store.list_payment_requests(
                    self.tenant_id, limit=self.batch_size
                )
            )
        deliveries = list(
            self._webhook_store.list_deliveries(
                self.tenant_id, limit=self.batch_size
            )
        )
        notifications = [
            {
                "tx_hash": (d.get("payload") or {}).get("tx_hash"),
                "event_id": d.get("event_id"),
                "status": d.get("status"),
            }
            for d in deliveries
            if d.get("status") == "DELIVERED"
        ]
        if self._verified_loader is not None:
            verified = list(self._verified_loader(self.tenant_id, self.batch_size))
        else:
            verified = [
                {
                    "tx_hash": r.get("verified_tx_hash") or (r.get("verification") or {}).get("tx_hash"),
                    "request_id": r.get("id"),
                }
                for r in requests
                if r.get("status") in ("VERIFIED", "CONFIRMED")
                and (r.get("verified_tx_hash") or (r.get("verification") or {}).get("tx_hash"))
            ]
        detected = (
            list(self._detected_loader(self.tenant_id, self.batch_size))
            if self._detected_loader is not None
            else list(verified)
        )
        internal = (
            list(self._internal_loader(self.tenant_id, self.batch_size))
            if self._internal_loader is not None
            else list(verified)
        )
        return {
            "detected_payments": detected,
            "verified_payments": verified,
            "payment_requests": requests,
            "internal_records": internal,
            "notifications": notifications,
            "next_cursor": next_cursor,
        }

    def run_once(
        self,
        *,
        run_id: str | None = None,
        cursor: str | None = None,
    ) -> ReconciliationRun:
        """Ejecuta una corrida idempotente de conciliación de solo lectura para `tenant_id`."""
        inputs = self._load_inputs(cursor=cursor)
        self.last_next_cursor: str | None = inputs["next_cursor"]
        result = run_reconciliation(
            detected_payments=inputs["detected_payments"],
            verified_payments=inputs["verified_payments"],
            payment_requests=inputs["payment_requests"],
            internal_records=inputs["internal_records"],
            notifications=inputs["notifications"],
        )
        effective_run_id = run_id or f"run_{uuid.uuid4().hex[:16]}"
        self._recon_store.save_run(
            {
                "run_id": effective_run_id,
                "tenant_id": self.tenant_id,
                "checked_payments": result.checked_payments,
                "checked_requests": result.checked_requests,
                "discrepancies": [
                    {
                        "id": d.id,
                        "type": d.type,
                        "description": d.description,
                        "related_payment_id": d.related_payment_id,
                        "related_request_id": d.related_request_id,
                        "evidence": d.evidence,
                        "status": d.status,
                    }
                    for d in result.discrepancies
                ],
            }
        )
        return ReconciliationRun(
            run_id=effective_run_id,
            discrepancies=result.discrepancies,
            checked_payments=result.checked_payments,
            checked_requests=result.checked_requests,
        )

    def run_forever(self) -> None:
        """Ejecuta conciliaciones periódicas hasta que `stop_event` sea activado."""
        while not self.stop_event.is_set():
            self.run_once()
            self.stop_event.wait(timeout=self.poll_seconds)


def _install_signal_handlers(stop_event: threading.Event) -> None:
    def _handle(_signum, _frame):
        stop_event.set()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, _handle)
        except (ValueError, OSError):
            pass


def main() -> None:
    dsn = os.environ.get("RIELX_DEV_DATABASE_URL", "").strip()
    if not dsn:
        raise RuntimeError("RIELX_DEV_DATABASE_URL es obligatorio para reconciliation_worker.py")
    tenant_id = os.environ.get("RIELX_RECON_TENANT_ID", "").strip()
    if not tenant_id:
        raise RuntimeError("RIELX_RECON_TENANT_ID es obligatorio para reconciliation_worker.py")

    env = os.environ.get("RIELX_ENV", "development").strip().lower()
    batch_size = int(os.environ.get("RIELX_RECON_BATCH_SIZE", "100"))
    poll_seconds = float(os.environ.get("RIELX_RECON_POLL_SECONDS", "60.0"))
    one_shot = os.environ.get("RIELX_RECON_ONE_SHOT", "0").strip().lower() in ("1", "true", "yes")

    stop_event = threading.Event()
    _install_signal_handlers(stop_event)

    pool = create_connection_pool(dsn, min_size=1, max_size=4)
    try:
        worker = ReconciliationWorker(
            tenant_id=tenant_id,
            enterprise_store=PostgresEnterpriseStore(pool=pool, env=env),
            webhook_store=PostgresWebhookStore(pool=pool, env=env),
            recon_store=PostgresReconciliationStore(pool=pool, env=env),
            batch_size=batch_size,
            poll_seconds=poll_seconds,
            stop_event=stop_event,
        )
        if one_shot:
            worker.run_once()
        else:
            logger.info("reconciliation_worker iniciado [tenant=%s env=%s]", tenant_id, env)
            worker.run_forever()
    finally:
        pool.close()


if __name__ == "__main__":
    main()
