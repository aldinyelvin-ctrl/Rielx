"""Pruebas PR 8: cableado de SecretKeyRing / resolve_secret en webhook_worker.py."""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import datetime, timezone
from typing import Any

from secret_crypto import AES_256_KEY_BYTES, SecretKeyRing
from webhook_worker import WebhookWorker
from webhooks_engine import WebhookEndpoint, verify_webhook_signature

FIXED_NOW = datetime(2026, 12, 24, 14, 0, 0, tzinfo=timezone.utc)


class _DeterministicAEADFake:
    def _stream(self, key: bytes, nonce: bytes, length: int) -> bytes:
        out = b""
        counter = 0
        while len(out) < length:
            out += hashlib.sha256(key + nonce + counter.to_bytes(4, "big")).digest()
            counter += 1
        return out[:length]

    def encrypt(self, key: bytes, nonce: bytes, plaintext: bytes, aad: bytes | None) -> bytes:
        ks = self._stream(key, nonce, len(plaintext))
        body = bytes(a ^ b for a, b in zip(plaintext, ks))
        tag = hmac.new(key, nonce + (aad or b"") + body, hashlib.sha256).digest()[:16]
        return body + tag

    def decrypt(self, key: bytes, nonce: bytes, ciphertext: bytes, aad: bytes | None) -> bytes:
        body, tag = ciphertext[:-16], ciphertext[-16:]
        expected = hmac.new(key, nonce + (aad or b"") + body, hashlib.sha256).digest()[:16]
        if not hmac.compare_digest(tag, expected):
            raise ValueError("auth tag mismatch")
        ks = self._stream(key, nonce, len(body))
        return bytes(a ^ b for a, b in zip(body, ks))


class _FakeStore:
    def __init__(self, endpoint: dict[str, Any], delivery: dict[str, Any]) -> None:
        self._endpoint = endpoint
        self._deliveries = [delivery]
        self.results: list[dict[str, Any]] = []

    def claim_outbox_deliveries(self, *, worker_id: str, limit: int = 10, lease_seconds: int = 30):
        out = self._deliveries[:limit]
        self._deliveries = self._deliveries[limit:]
        return out

    def get_endpoint_for_dispatch(self, tenant_id: str, endpoint_id: str):
        return self._endpoint

    def mark_delivery_result(self, **kwargs: Any) -> bool:
        self.results.append(dict(kwargs))
        return True


def _delivery(*, secret_key_version: str | None = None) -> dict[str, Any]:
    return {
        "delivery_id": "whd_pr8",
        "event_id": "evt_pr8",
        "endpoint_id": "whe_pr8",
        "tenant_id": "tenant_pr8",
        "event_type": "payment.verified",
        "payload": {"event": "payment.verified"},
        "attempt": 1,
        "fencing_token": 1,
        "secret_key_version": secret_key_version,
    }


def test_worker_signs_with_aes256_gcm_and_null_key_version_fallback():
    k1 = b"a" * AES_256_KEY_BYTES
    ring = SecretKeyRing({"v1": k1}, active_version="v1", backend=_DeterministicAEADFake())
    enc = ring.encrypt("WH_GCM_SECRET_123")

    endpoint = {
        "id": "whe_pr8",
        "tenant_id": "tenant_pr8",
        "url": "https://merchant.example/hook",
        "active_secret": None,
        "active_secret_ciphertext": enc.ciphertext,
        "active_secret_nonce": enc.nonce,
        "secret_key_version": "v1",
        "encryption_alg": "AES-256-GCM",
        "enabled": True,
    }
    captured: list[tuple[dict[str, str], bytes]] = []
    store = _FakeStore(endpoint, _delivery(secret_key_version=None))

    worker = WebhookWorker(
        store,
        worker_id="w_pr8",
        keyring=ring,
        http_sender=lambda _u, h, b, _t: (captured.append((h, b)), 200)[1],
        clock_utc=lambda: FIXED_NOW,
    )
    assert worker.process_once() == 1
    assert store.results[0]["status"] == "DELIVERED"

    headers, body = captured[0]
    ep_obj = WebhookEndpoint("whe_pr8", "tenant_pr8", endpoint["url"], "WH_GCM_SECRET_123")
    assert verify_webhook_signature(
        ep_obj,
        event_id=headers["X-Rielx-Event-Id"],
        timestamp=headers["X-Rielx-Webhook-Timestamp"],
        payload_bytes=body,
        signature=headers["X-Rielx-Webhook-Signature"],
        now_seconds=int(FIXED_NOW.timestamp()),
    )


def test_worker_legacy_plain_and_sanitized_decrypt_error():
    # LEGACY_PLAIN permitido
    ep_legacy = {
        "id": "whe_pr8",
        "tenant_id": "tenant_pr8",
        "url": "https://merchant.example/hook",
        "active_secret": "LEGACY_PLAIN_SEC",
        "encryption_alg": "LEGACY_PLAIN",
        "enabled": True,
    }
    s_ok = _FakeStore(ep_legacy, _delivery())
    w_ok = WebhookWorker(
        s_ok,
        worker_id="w_leg",
        allow_legacy_plain=True,
        http_sender=lambda _u, _h, _b, _t: 200,
        clock_utc=lambda: FIXED_NOW,
    )
    w_ok.process_once()
    assert s_ok.results[0]["status"] == "DELIVERED"

    # LEGACY_PLAIN bloqueado -> FAILED sanitizado sin exponer el secreto
    s_blk = _FakeStore(ep_legacy, _delivery())
    w_blk = WebhookWorker(
        s_blk,
        worker_id="w_blk",
        allow_legacy_plain=False,
        http_sender=lambda _u, _h, _b, _t: 200,
        clock_utc=lambda: FIXED_NOW,
    )
    w_blk.process_once()
    res = s_blk.results[0]
    assert res["status"] == "FAILED"
    assert res["last_error"] == "SECRET_DECRYPT_ERROR"
    assert "LEGACY_PLAIN_SEC" not in json.dumps(res)
