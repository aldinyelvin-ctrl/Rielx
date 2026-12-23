"""Pruebas P0-4: worker durable de transactional outbox (unitarias + live PG opcional)."""

from __future__ import annotations

import json
import os
import threading
import uuid
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

import pytest

from webhook_worker import WebhookWorker, compute_backoff_seconds
from webhooks_engine import WebhookEndpoint, verify_webhook_signature

FIXED_NOW = datetime(2026, 12, 23, 15, 0, 0, tzinfo=timezone.utc)


class _FakeWebhookStore:
    def __init__(self, endpoints: dict[tuple[str, str], dict[str, Any]], deliveries: list[dict[str, Any]]):
        self.endpoints = endpoints
        self.deliveries = deliveries
        self.results: list[dict[str, Any]] = []
        self.mark_return_value = True

    def claim_outbox_deliveries(self, *, worker_id: str, limit: int = 10, lease_seconds: int = 30):
        claimed = self.deliveries[:limit]
        self.deliveries = self.deliveries[limit:]
        return claimed

    def get_endpoint_for_dispatch(self, tenant_id: str, endpoint_id: str):
        return self.endpoints.get((tenant_id, endpoint_id))

    def mark_delivery_result(self, **kwargs: Any) -> bool:
        self.results.append(dict(kwargs))
        return self.mark_return_value


def _sample_delivery(*, tenant_id: str = "t1", endpoint_id: str = "whe_1", attempt: int = 1, fencing_token: int = 1):
    return {
        "delivery_id": f"whd_{uuid.uuid4().hex[:8]}",
        "event_id": "evt_001",
        "endpoint_id": endpoint_id,
        "tenant_id": tenant_id,
        "event_type": "payment.verified",
        "payload": {"event": "payment.verified", "delivered_amount": "10.00"},
        "attempt": attempt,
        "fencing_token": fencing_token,
    }


def _sample_endpoint(*, tenant_id: str = "t1", endpoint_id: str = "whe_1", enabled: bool = True, secret: str = "wh_sec_123"):
    return {
        "id": endpoint_id,
        "tenant_id": tenant_id,
        "url": "https://merchant.example/hook",
        "active_secret": secret,
        "enabled": enabled,
    }


def test_compute_backoff_seconds_exponential_and_capped():
    assert compute_backoff_seconds(1, base_seconds=10, max_seconds=3600) == 10
    assert compute_backoff_seconds(2, base_seconds=10, max_seconds=3600) == 20
    assert compute_backoff_seconds(3, base_seconds=10, max_seconds=3600) == 40
    assert compute_backoff_seconds(4, base_seconds=10, max_seconds=3600) == 80
    assert compute_backoff_seconds(20, base_seconds=10, max_seconds=120) == 120
    assert compute_backoff_seconds(1000, base_seconds=10, max_seconds=3600) == 3600


def test_worker_200_signs_hmac_and_marks_delivered():
    captured: list[tuple[str, dict[str, str], bytes]] = []

    def sender(url: str, headers: dict[str, str], body: bytes, timeout: float) -> int:
        captured.append((url, headers, body))
        return 200

    store = _FakeWebhookStore(
        {("t1", "whe_1"): _sample_endpoint(secret="ENC:my_real_secret")},
        [_sample_delivery(attempt=1, fencing_token=1)],
    )
    worker = WebhookWorker(
        store,
        worker_id="w1",
        http_sender=sender,
        secret_decryptor=lambda ct: ct.removeprefix("ENC:"),
        clock_utc=lambda: FIXED_NOW,
    )
    assert worker.process_once() == 1
    assert len(store.results) == 1
    res = store.results[0]
    assert res["status"] == "DELIVERED"
    assert res["http_status"] == 200
    assert res["last_error"] is None

    url, headers, body = captured[0]
    assert url == "https://merchant.example/hook"
    ep = WebhookEndpoint("whe_1", "t1", url, "my_real_secret")
    assert verify_webhook_signature(
        ep,
        event_id=headers["X-Rielx-Event-Id"],
        timestamp=headers["X-Rielx-Webhook-Timestamp"],
        payload_bytes=body,
        signature=headers["X-Rielx-Webhook-Signature"],
        now_seconds=int(FIXED_NOW.timestamp()),
    )


def test_worker_500_and_timeout_mark_retryable_sanitized_then_failed_at_max_attempts():
    # 500 con attempt=2 < max_attempts=3 -> RETRYABLE con backoff
    store_500 = _FakeWebhookStore(
        {("t1", "whe_1"): _sample_endpoint()},
        [_sample_delivery(attempt=2, fencing_token=2)],
    )
    w_500 = WebhookWorker(
        store_500,
        worker_id="w1",
        max_attempts=3,
        backoff_base_seconds=10,
        http_sender=lambda _u, _h, _b, _t: 500,
        clock_utc=lambda: FIXED_NOW,
    )
    w_500.process_once()
    r = store_500.results[0]
    assert r["status"] == "RETRYABLE"
    assert r["last_error"] == "HTTP 500"
    assert r["next_attempt_at"] == (FIXED_NOW + timedelta(seconds=20)).isoformat()

    # TIMEOUT con attempt=1 < max_attempts=3 -> RETRYABLE sanitizado
    def raise_timeout(_u, _h, _b, _t):
        raise TimeoutError("SECRET_URL_TOKEN_SHOULD_NOT_LEAK")

    store_to = _FakeWebhookStore(
        {("t1", "whe_1"): _sample_endpoint()},
        [_sample_delivery(attempt=1, fencing_token=1)],
    )
    w_to = WebhookWorker(
        store_to,
        worker_id="w1",
        max_attempts=3,
        http_sender=raise_timeout,
        clock_utc=lambda: FIXED_NOW,
    )
    w_to.process_once()
    r_to = store_to.results[0]
    assert r_to["status"] == "RETRYABLE"
    assert r_to["last_error"] == "TIMEOUT"
    assert "SECRET_URL_TOKEN" not in json.dumps(r_to)

    # attempt >= max_attempts -> FAILED terminal
    store_max = _FakeWebhookStore(
        {("t1", "whe_1"): _sample_endpoint()},
        [_sample_delivery(attempt=3, fencing_token=3)],
    )
    w_max = WebhookWorker(
        store_max,
        worker_id="w1",
        max_attempts=3,
        http_sender=lambda _u, _h, _b, _t: 503,
        clock_utc=lambda: FIXED_NOW,
    )
    w_max.process_once()
    assert store_max.results[0]["status"] == "FAILED"
    assert store_max.results[0]["last_error"] == "HTTP 503"
    assert store_max.results[0]["next_attempt_at"] is None


def test_worker_4xx_permanent_vs_429_retryable_and_disabled_endpoint():
    for code, expected in ((404, "FAILED"), (400, "FAILED"), (429, "RETRYABLE"), (408, "RETRYABLE")):
        store = _FakeWebhookStore(
            {("t1", "whe_1"): _sample_endpoint()},
            [_sample_delivery(attempt=1, fencing_token=1)],
        )
        worker = WebhookWorker(
            store,
            worker_id="w1",
            max_attempts=5,
            http_sender=lambda _u, _h, _b, _t, c=code: c,
            clock_utc=lambda: FIXED_NOW,
        )
        worker.process_once()
        assert store.results[0]["status"] == expected
        assert store.results[0]["last_error"] == f"HTTP {code}"

    # Endpoint deshabilitado -> FAILED ENDPOINT_DISABLED
    store_dis = _FakeWebhookStore(
        {("t1", "whe_1"): _sample_endpoint(enabled=False)},
        [_sample_delivery(attempt=1, fencing_token=1)],
    )
    w_dis = WebhookWorker(store_dis, worker_id="w1", http_sender=lambda _u, _h, _b, _t: 200)
    w_dis.process_once()
    assert store_dis.results[0]["status"] == "FAILED"
    assert store_dis.results[0]["last_error"] == "ENDPOINT_DISABLED"


def test_worker_stale_fencing_and_graceful_stop():
    store = _FakeWebhookStore(
        {("t1", "whe_1"): _sample_endpoint()},
        [_sample_delivery(attempt=1, fencing_token=1)],
    )
    store.mark_return_value = False
    worker = WebhookWorker(
        store,
        worker_id="stale_w",
        http_sender=lambda _u, _h, _b, _t: 200,
        poll_seconds=0.05,
    )
    # No debe lanzar excepción aunque mark_delivery_result retorne False
    assert worker.process_once() == 1

    # stop_event detiene run_forever limpiamente
    worker.stop_event.set()
    worker.run_forever()


class _ReceiverServer:
    def __init__(self, status_codes: list[int]):
        self.status_codes = list(status_codes)
        self.received: list[tuple[dict[str, str], bytes]] = []
        outer = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                outer.received.append((dict(self.headers), body))
                code = outer.status_codes.pop(0) if outer.status_codes else 200
                self.send_response(code)
                self.end_headers()

            def log_message(self, format, *args):
                return

        self.server = HTTPServer(("127.0.0.1", 0), _Handler)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}/hook"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.server.shutdown()
        self.server.server_close()


@pytest.mark.skipif(
    not os.environ.get("RIELX_DEV_DATABASE_URL"),
    reason="RIELX_DEV_DATABASE_URL no configurado en esta sesión",
)
def test_live_postgres_worker_delivery_retry_stale_fencing_and_tenant_isolation():
    from db_pool import create_connection_pool
    from enterprise_v1_store import PostgresEnterpriseStore
    from phase6_postgres_stores import PostgresWebhookStore
    from tenant_auth_store import PostgresAuditStore, PostgresTenantAuthStore

    dsn = os.environ["RIELX_DEV_DATABASE_URL"]
    pool = create_connection_pool(dsn, min_size=1, max_size=4)
    try:
        auth_store = PostgresTenantAuthStore(pool=pool, env="development")
        audit_store = PostgresAuditStore(pool=pool, env="development")
        ent_store = PostgresEnterpriseStore(pool=pool, env="development")
        wh_store = PostgresWebhookStore(pool=pool, env="development")

        tenant_a = f"t_p04_a_{uuid.uuid4().hex[:8]}"
        tenant_b = f"t_p04_b_{uuid.uuid4().hex[:8]}"
        auth_store.create_tenant(tenant_id=tenant_a, name="P04 A", environment="development")
        auth_store.create_tenant(tenant_id=tenant_b, name="P04 B", environment="development")

        def _enqueue(tenant_id: str, url: str, secret: str) -> tuple[str, str]:
            ep_id = f"whe_{uuid.uuid4().hex[:12]}"
            wh_store.save_endpoint(
                {
                    "id": ep_id,
                    "tenant_id": tenant_id,
                    "url": url,
                    "active_secret": secret,
                    "enabled": True,
                    "events": ["payment.verified"],
                }
            )
            e2e = f"E2E-{uuid.uuid4().hex[:10].upper()}"
            pr_id = f"pr_{uuid.uuid4().hex[:12]}"
            ent_store.save_payment_request_with_idempotency(
                tenant_id=tenant_id,
                idempotency_key=f"idem_{e2e}",
                request_hash="h_" + e2e,
                payment_request={
                    "id": pr_id,
                    "tenant_id": tenant_id,
                    "network": "STELLAR",
                    "symbol": "XLM",
                    "asset_id": "stellar:XLM:native",
                    "amount": "10.0000000",
                    "internal_reference": f"REF-{e2e}",
                    "end_to_end_id": e2e,
                    "status": "PENDING",
                    "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                },
                status_code=201,
                response_body={"success": True, "data": {"id": pr_id}},
            )
            ent_store.mark_payment_verified(
                tenant_id=tenant_id,
                end_to_end_id=e2e,
                tx_hash=f"tx_{uuid.uuid4().hex}",
                delivered_amount="10.0000000",
                evidence={"verified": True},
                outbox_payload={"event": "payment.verified", "end_to_end_id": e2e},
                subscribed_endpoint_ids=[ep_id],
            )
            return ep_id, e2e

        # 1. Entrega exitosa (attempt 0 -> 1, fencing_token 1) + aislamiento tenant_a/tenant_b
        with _ReceiverServer([200, 200]) as srv:
            ep_a, _ = _enqueue(tenant_a, srv.url, "sec_a")
            ep_b, _ = _enqueue(tenant_b, srv.url, "sec_b")
            worker = WebhookWorker(wh_store, worker_id="w_live_ok", batch_size=10, lease_seconds=30)
            assert worker.process_once() >= 2

            d_a = [d for d in wh_store.list_deliveries(tenant_a) if d["endpoint_id"] == ep_a][0]
            d_b = [d for d in wh_store.list_deliveries(tenant_b) if d["endpoint_id"] == ep_b][0]
            assert d_a["status"] == "DELIVERED"
            assert d_a["attempt"] == 1
            assert d_a["fencing_token"] == 1
            assert d_b["status"] == "DELIVERED"
            assert d_b["tenant_id"] == tenant_b

        # 2. Receptor devuelve 503 -> RETRYABLE; segundo intento -> DELIVERED (attempt 2, fencing_token 2)
        with _ReceiverServer([503, 200]) as srv:
            ep_retry, _ = _enqueue(tenant_a, srv.url, "sec_retry")
            w_r1 = WebhookWorker(wh_store, worker_id="w_r1", max_attempts=3, backoff_base_seconds=10)
            w_r1.process_once()
            row_r1 = [d for d in wh_store.list_deliveries(tenant_a) if d["endpoint_id"] == ep_retry][0]
            assert row_r1["status"] == "RETRYABLE"
            assert row_r1["last_error"] == "HTTP 503"
            assert row_r1["attempt"] == 1

            # Simular vencimiento de next_attempt_at
            with pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE webhook_deliveries SET next_attempt_at = NOW() - INTERVAL '1 second' WHERE delivery_id = %s",
                        (row_r1["delivery_id"],),
                    )
                conn.commit()

            w_r2 = WebhookWorker(wh_store, worker_id="w_r2", max_attempts=3)
            w_r2.process_once()
            row_r2 = [d for d in wh_store.list_deliveries(tenant_a) if d["endpoint_id"] == ep_retry][0]
            assert row_r2["status"] == "DELIVERED"
            assert row_r2["attempt"] == 2
            assert row_r2["fencing_token"] == 2

        # 3. Reinicio simulado + stale worker
        with _ReceiverServer([200]) as srv:
            ep_stale, _ = _enqueue(tenant_a, srv.url, "sec_stale")
            claimed_a = wh_store.claim_outbox_deliveries(worker_id="w_stale_a", limit=10, lease_seconds=30)
            target = [c for c in claimed_a if c["endpoint_id"] == ep_stale][0]
            assert target["fencing_token"] == 1

            # Expirar lease de worker A
            with pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        "UPDATE webhook_deliveries SET lease_expires_at = NOW() - INTERVAL '1 second' WHERE delivery_id = %s",
                        (target["delivery_id"],),
                    )
                conn.commit()

            # Worker B reclama (fencing_token=2) y entrega DELIVERED
            w_b = WebhookWorker(wh_store, worker_id="w_fresh_b", lease_seconds=30)
            w_b.process_once()
            row_final = [d for d in wh_store.list_deliveries(tenant_a) if d["endpoint_id"] == ep_stale][0]
            assert row_final["status"] == "DELIVERED"
            assert row_final["fencing_token"] == 2

            # Worker A intenta cerrar con fencing_token=1 -> False y audit_events registra stale
            ok_stale = wh_store.mark_delivery_result(
                tenant_id=tenant_a,
                delivery_id=target["delivery_id"],
                worker_id="w_stale_a",
                fencing_token=1,
                status="FAILED",
                http_status=500,
                last_error="HTTP 500",
            )
            assert ok_stale is False
            events = audit_store.list_events(tenant_a, action="webhook.stale_fencing_token")
            assert any(e["resource_id"] == target["delivery_id"] for e in events)
    finally:
        pool.close()
