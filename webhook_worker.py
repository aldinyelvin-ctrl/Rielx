"""Worker durable de Transactional Outbox para entrega de webhooks sobre PostgreSQL."""

from __future__ import annotations

import json
import logging
import os
import signal
import socket
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from db_pool import create_connection_pool
from phase6_postgres_stores import PostgresWebhookStore
from secret_crypto import SecretCryptoError, SecretKeyRing, resolve_secret
from webhooks_engine import sign_webhook_payload

logger = logging.getLogger(__name__)

HttpSender = Callable[[str, dict[str, str], bytes, float], int]


def compute_backoff_seconds(
    attempt: int,
    *,
    base_seconds: int = 10,
    max_seconds: int = 3600,
) -> int:
    """Calcula backoff exponencial acotado para reintentos de webhook."""
    safe_base = max(1, int(base_seconds))
    safe_max = max(safe_base, int(max_seconds))
    exponent = max(0, int(attempt) - 1)
    # Evita overflow en potencias grandes antes de acotar.
    if exponent >= 30:
        return safe_max
    return min(safe_max, safe_base * (2 ** exponent))


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Evita seguir redirecciones automáticamente en entregas webhook."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def default_http_sender(
    url: str,
    headers: dict[str, str],
    body: bytes,
    timeout_seconds: float,
) -> int:
    """Envía un webhook POST sin seguir redirecciones y retorna el código HTTP."""
    opener = urllib.request.build_opener(_NoRedirectHandler())
    req = urllib.request.Request(url=url, data=body, headers=headers, method="POST")
    try:
        with opener.open(req, timeout=timeout_seconds) as resp:
            return int(resp.getcode())
    except urllib.error.HTTPError as exc:
        return int(exc.code)


def _classify_http_status(status_code: int, attempt: int, max_attempts: int) -> tuple[str, str | None]:
    if 200 <= status_code < 300:
        return "DELIVERED", None
    err_code = f"HTTP {status_code}"
    # 4xx permanentes (excepto 408 Request Timeout y 429 Too Many Requests).
    if 400 <= status_code < 500 and status_code not in (408, 429):
        return "FAILED", err_code
    if attempt >= max_attempts:
        return "FAILED", err_code
    return "RETRYABLE", err_code


def _classify_exception(exc: BaseException) -> str:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "TIMEOUT"
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return "TIMEOUT"
        return "CONNECTION_ERROR"
    if isinstance(exc, (ConnectionError, OSError)):
        return "CONNECTION_ERROR"
    return "DELIVERY_ERROR"


class WebhookWorker:
    """Procesa entregas pendientes desde `webhook_deliveries` con lease + fencing token."""

    def __init__(
        self,
        webhook_store: Any,
        *,
        worker_id: str | None = None,
        batch_size: int = 10,
        lease_seconds: int = 30,
        poll_seconds: float = 2.0,
        http_timeout_seconds: float = 5.0,
        max_attempts: int = 5,
        backoff_base_seconds: int = 10,
        backoff_max_seconds: int = 3600,
        http_sender: HttpSender | None = None,
        secret_decryptor: Callable[[str], str] | None = None,
        keyring: SecretKeyRing | None = None,
        allow_legacy_plain: bool = True,
        clock_utc: Callable[[], datetime] | None = None,
        stop_event: threading.Event | None = None,
    ) -> None:
        self._store = webhook_store
        self.worker_id = worker_id or f"whw_{socket.gethostname()}_{os.getpid()}"
        self.batch_size = max(1, int(batch_size))
        self.lease_seconds = max(1, int(lease_seconds))
        self.poll_seconds = max(0.05, float(poll_seconds))
        self.http_timeout_seconds = max(0.1, float(http_timeout_seconds))
        self.max_attempts = max(1, int(max_attempts))
        self.backoff_base_seconds = max(1, int(backoff_base_seconds))
        self.backoff_max_seconds = max(self.backoff_base_seconds, int(backoff_max_seconds))
        self._http_sender = http_sender or default_http_sender
        self._secret_decryptor = secret_decryptor
        self._keyring = keyring
        self._allow_legacy_plain = bool(allow_legacy_plain)
        self._clock_utc = clock_utc or (lambda: datetime.now(timezone.utc))
        self.stop_event = stop_event if stop_event is not None else threading.Event()

    def _resolve_endpoint_secret(
        self,
        endpoint: dict[str, Any],
        delivery: dict[str, Any],
    ) -> str:
        alg = (endpoint.get("encryption_alg") or "LEGACY_PLAIN").strip()
        if self._secret_decryptor is not None and alg == "LEGACY_PLAIN":
            return self._secret_decryptor(endpoint["active_secret"])
        effective_version = delivery.get("secret_key_version") or endpoint.get(
            "secret_key_version"
        )
        return resolve_secret(
            keyring=self._keyring,
            legacy_plain=endpoint.get("active_secret"),
            ciphertext=endpoint.get("active_secret_ciphertext"),
            nonce=endpoint.get("active_secret_nonce"),
            key_version=effective_version,
            encryption_alg=alg,
            allow_legacy_plain=self._allow_legacy_plain,
        )

    def _mark(
        self,
        delivery: dict[str, Any],
        *,
        status: str,
        http_status: int | None,
        last_error: str | None,
        next_attempt_at: str | None = None,
    ) -> bool:
        accepted = bool(
            self._store.mark_delivery_result(
                tenant_id=delivery["tenant_id"],
                delivery_id=delivery["delivery_id"],
                worker_id=self.worker_id,
                fencing_token=int(delivery["fencing_token"]),
                status=status,
                http_status=http_status,
                next_attempt_at=next_attempt_at,
                last_error=last_error,
            )
        )
        if not accepted:
            logger.warning(
                "Resultado descartado por fencing_token/lease obsoleto [delivery_id=%s tenant=%s]",
                delivery["delivery_id"],
                delivery["tenant_id"],
            )
        return accepted

    def _process_single(self, delivery: dict[str, Any]) -> bool:
        tenant_id = delivery["tenant_id"]
        endpoint_id = delivery["endpoint_id"]
        event_id = delivery["event_id"]
        event_type = delivery["event_type"]
        attempt = int(delivery["attempt"])

        endpoint = self._store.get_endpoint_for_dispatch(tenant_id, endpoint_id)
        if endpoint is None or not endpoint.get("enabled", False):
            return self._mark(
                delivery,
                status="FAILED",
                http_status=None,
                last_error="ENDPOINT_DISABLED",
            )

        now_dt = self._clock_utc()
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        ts_str = str(int(now_dt.timestamp()))

        payload_obj = delivery.get("payload")
        if isinstance(payload_obj, str):
            raw_payload = payload_obj.encode("utf-8")
        else:
            raw_payload = json.dumps(
                payload_obj if payload_obj is not None else {},
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")

        try:
            secret = self._resolve_endpoint_secret(endpoint, delivery)
        except SecretCryptoError:
            logger.warning(
                "Error descifrando secreto webhook [delivery_id=%s endpoint_id=%s tenant=%s]",
                delivery["delivery_id"],
                endpoint_id,
                tenant_id,
            )
            return self._mark(
                delivery,
                status="FAILED",
                http_status=None,
                last_error="SECRET_DECRYPT_ERROR",
            )
        signature = sign_webhook_payload(secret, event_id, ts_str, raw_payload)
        headers = {
            "Content-Type": "application/json",
            "X-Rielx-Event-Id": event_id,
            "X-Rielx-Event-Type": event_type,
            "X-Rielx-Webhook-Timestamp": ts_str,
            "X-Rielx-Webhook-Signature": signature,
        }

        http_status: int | None = None
        try:
            http_status = int(
                self._http_sender(
                    endpoint["url"],
                    headers,
                    raw_payload,
                    self.http_timeout_seconds,
                )
            )
            status, last_error = _classify_http_status(
                http_status, attempt, self.max_attempts
            )
        except Exception as exc:
            err_code = _classify_exception(exc)
            logger.warning(
                "Error enviando webhook [delivery_id=%s event_id=%s attempt=%s code=%s]",
                delivery["delivery_id"],
                event_id,
                attempt,
                err_code,
            )
            status = "FAILED" if attempt >= self.max_attempts else "RETRYABLE"
            last_error = err_code

        next_attempt_iso: str | None = None
        if status == "RETRYABLE":
            delay = compute_backoff_seconds(
                attempt,
                base_seconds=self.backoff_base_seconds,
                max_seconds=self.backoff_max_seconds,
            )
            next_attempt_iso = (now_dt + timedelta(seconds=delay)).astimezone(
                timezone.utc
            ).isoformat()

        return self._mark(
            delivery,
            status=status,
            http_status=http_status,
            last_error=last_error,
            next_attempt_at=next_attempt_iso,
        )

    def process_once(self) -> int:
        """Reclama y procesa hasta `batch_size` entregas pendientes/reintentables."""
        claimed = self._store.claim_outbox_deliveries(
            worker_id=self.worker_id,
            limit=self.batch_size,
            lease_seconds=self.lease_seconds,
        )
        processed = 0
        for delivery in claimed:
            if self.stop_event.is_set():
                break
            self._process_single(delivery)
            processed += 1
        return processed

    def run_forever(self) -> None:
        """Ejecuta el ciclo de polling hasta que `stop_event` sea activado."""
        while not self.stop_event.is_set():
            processed = self.process_once()
            if processed == 0:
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
        raise RuntimeError("RIELX_DEV_DATABASE_URL es obligatorio para iniciar webhook_worker.py")

    env = os.environ.get("RIELX_ENV", "development").strip().lower()
    worker_id = os.environ.get("RIELX_WEBHOOK_WORKER_ID") or None
    poll_seconds = float(os.environ.get("RIELX_WEBHOOK_POLL_SECONDS", "2.0"))
    batch_size = int(os.environ.get("RIELX_WEBHOOK_BATCH_SIZE", "10"))
    lease_seconds = int(os.environ.get("RIELX_WEBHOOK_LEASE_SECONDS", "30"))
    http_timeout = float(os.environ.get("RIELX_WEBHOOK_HTTP_TIMEOUT", "5.0"))
    max_attempts = int(os.environ.get("RIELX_WEBHOOK_MAX_ATTEMPTS", "5"))
    backoff_base = int(os.environ.get("RIELX_WEBHOOK_BACKOFF_BASE", "10"))

    stop_event = threading.Event()
    _install_signal_handlers(stop_event)

    pool = create_connection_pool(dsn, min_size=1, max_size=4)
    try:
        store = PostgresWebhookStore(pool=pool, env=env)
        worker = WebhookWorker(
            store,
            worker_id=worker_id,
            batch_size=batch_size,
            lease_seconds=lease_seconds,
            poll_seconds=poll_seconds,
            http_timeout_seconds=http_timeout,
            max_attempts=max_attempts,
            backoff_base_seconds=backoff_base,
            stop_event=stop_event,
        )
        logger.info("webhook_worker iniciado [worker_id=%s env=%s]", worker.worker_id, env)
        worker.run_forever()
    finally:
        pool.close()


if __name__ == "__main__":
    main()
