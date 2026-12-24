"""Worker CLI de retención y purga por lotes acotados (sin tocar evidencia financiera)."""

from __future__ import annotations

import logging
import os
import signal
import threading
import time
from datetime import datetime, timezone
from typing import Any

from db_pool import create_connection_pool
from replay_cache_store import PostgresReplayCache

logger = logging.getLogger(__name__)


class RetentionWorker:
    """Ejecuta purga acotada de `hmac_replay_cache` y retención de `idempotency_keys` (>12 meses).

    NUNCA modifica ni elimina `payment_requests`, `payment_verifications`, `outbox_events`,
    `webhook_deliveries`, `reconciliation_*`, `report_metadata` ni `audit_events`.
    """

    def __init__(
        self,
        *,
        replay_cache: Any,
        pool: Any,
        batch_size: int = 1000,
        max_batches: int = 5,
        dry_run_idempotency: bool = True,
        stop_event: threading.Event | None = None,
    ) -> None:
        self._replay_cache = replay_cache
        self._pool = pool
        self.batch_size = max(1, min(int(batch_size), 10000))
        self.max_batches = max(1, min(int(max_batches), 100))
        self.dry_run_idempotency = bool(dry_run_idempotency)
        self.stop_event = stop_event if stop_event is not None else threading.Event()

    def purge_replay_cache(self, *, now_seconds: int | None = None) -> int:
        total = 0
        for _ in range(self.max_batches):
            if self.stop_event.is_set():
                break
            deleted = int(
                self._replay_cache.purge_expired(
                    now_seconds=now_seconds,
                    limit=self.batch_size,
                )
            )
            total += deleted
            if deleted < self.batch_size:
                break
        return total

    def check_or_purge_idempotency_keys(
        self, *, now_seconds: int | None = None
    ) -> dict[str, int | bool]:
        """Cuenta o purga `idempotency_keys` vencidas (`retain_until <= now`)."""
        ts = int(time.time()) if now_seconds is None else int(now_seconds)
        now_dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        total = 0

        with self._pool.connection() as conn:
            with conn.cursor() as cur:
                if self.dry_run_idempotency:
                    cur.execute(
                        """
                        SELECT COUNT(*) AS expired_count
                        FROM idempotency_keys
                        WHERE retain_until <= %s
                        """,
                        (now_dt,),
                    )
                    row = cur.fetchone()
                    count = int(row["expired_count"] if isinstance(row, dict) else row[0])
                    return {"dry_run": True, "affected": count}

                for _ in range(self.max_batches):
                    if self.stop_event.is_set():
                        break
                    cur.execute(
                        """
                        DELETE FROM idempotency_keys
                        WHERE ctid IN (
                            SELECT ctid
                            FROM idempotency_keys
                            WHERE retain_until <= %s
                            LIMIT %s
                        )
                        """,
                        (now_dt, self.batch_size),
                    )
                    deleted = int(cur.rowcount or 0)
                    total += deleted
                    if deleted < self.batch_size:
                        break
            conn.commit()
        return {"dry_run": False, "affected": total}

    def run_once(self, *, now_seconds: int | None = None) -> dict[str, Any]:
        replay_purged = self.purge_replay_cache(now_seconds=now_seconds)
        idem_result = self.check_or_purge_idempotency_keys(now_seconds=now_seconds)
        return {
            "replay_cache_purged": replay_purged,
            "idempotency_keys": idem_result,
        }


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
        raise RuntimeError("RIELX_DEV_DATABASE_URL es obligatorio para retention_worker.py")
    env = os.environ.get("RIELX_ENV", "development").strip().lower()
    batch_size = int(os.environ.get("RIELX_RETENTION_BATCH_SIZE", "1000"))
    max_batches = int(os.environ.get("RIELX_RETENTION_MAX_BATCHES", "5"))
    dry_run = os.environ.get("RIELX_RETENTION_DRY_RUN", "1").strip().lower() not in (
        "0",
        "false",
        "no",
    )

    stop_event = threading.Event()
    _install_signal_handlers(stop_event)

    pool = create_connection_pool(dsn, min_size=1, max_size=2)
    try:
        cache = PostgresReplayCache(pool=pool, env=env)
        worker = RetentionWorker(
            replay_cache=cache,
            pool=pool,
            batch_size=batch_size,
            max_batches=max_batches,
            dry_run_idempotency=dry_run,
            stop_event=stop_event,
        )
        summary = worker.run_once()
        logger.info("retention_worker completado: %s", summary)
    finally:
        pool.close()


if __name__ == "__main__":
    main()
