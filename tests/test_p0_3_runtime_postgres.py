"""Pruebas P0-3: integración runtime HTTP <-> PostgreSQL (unitarias con fakes + live PG opcional)."""

from __future__ import annotations

import json
import os
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from blockchain_adapter_contract import (
    MultiProviderVerificationResult,
    ProviderVerification,
)
from dev_server import create_dev_app
from enterprise_auth import ApiKeyRecord, compute_hmac_signature
from enterprise_v1_api import InMemoryEnterpriseStore


class _FakeAdapter:
    network = "STELLAR"

    def __init__(self, *, verified: bool = True, reason: str | None = None):
        self._verified = verified
        self._reason = reason

    def verify_transaction(
        self,
        tx_hash: str,
        *,
        expected_destination: str,
        expected_amount: str,
        asset_id: str,
        expected_source: str | None = None,
        metadata: dict | None = None,
    ) -> MultiProviderVerificationResult:
        return MultiProviderVerificationResult(
            verified=self._verified,
            tx_hash=tx_hash,
            network="STELLAR",
            asset_id=asset_id,
            discrepancy_detected=not self._verified,
            discrepancy_reason=self._reason,
            provider_results=(
                ProviderVerification(
                    provider_name="fake",
                    verified=self._verified,
                    tx_hash=tx_hash,
                    delivered_amount=expected_amount if self._verified else "1.00",
                    ledger_index=10,
                    raw_status="SUCCESS" if self._verified else "MISMATCH",
                ),
            ),
        )


class _FakeWebhookStore:
    def __init__(self) -> None:
        self.endpoints: dict[str, dict[str, Any]] = {}
        self.deliveries: list[dict[str, Any]] = []

    def save_endpoint(self, endpoint: dict[str, Any]) -> None:
        self.endpoints[endpoint["id"]] = dict(endpoint)

    def list_endpoints(self, tenant_id: str, *, enabled_only: bool = False) -> list[dict[str, Any]]:
        return [
            {
                "id": ep["id"],
                "tenant_id": ep["tenant_id"],
                "url": ep["url"],
                "events": ep.get("events", ["payment.verified"]),
                "enabled": ep.get("enabled", True),
                "has_active_secret": bool(ep.get("active_secret")),
                "has_previous_secret": bool(ep.get("previous_secret")),
                "created_at": datetime(2026, 12, 23, 12, 0, tzinfo=timezone.utc),
            }
            for ep in self.endpoints.values()
            if ep["tenant_id"] == tenant_id and (not enabled_only or ep.get("enabled", True))
        ]

    def list_deliveries(self, tenant_id: str, *, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        return [
            d
            for d in self.deliveries
            if d["tenant_id"] == tenant_id and (status is None or d["status"] == status)
        ][:limit]


class _FakeReconStore:
    def __init__(self) -> None:
        self.runs: list[dict[str, Any]] = []
        self.discrepancies: list[dict[str, Any]] = []
        self.call_order: list[str] = []

    def save_run(self, run: dict[str, Any]) -> None:
        self.call_order.append("save_run")
        self.runs.append(
            {
                **run,
                "created_at": datetime.now(timezone.utc),
            }
        )

    def record_discrepancy(self, **kwargs: Any) -> None:
        self.call_order.append("record_discrepancy")
        run_ids = {(r["tenant_id"], r["run_id"]) for r in self.runs}
        assert (kwargs["tenant_id"], kwargs["run_id"]) in run_ids
        self.discrepancies.append(
            {
                "id": kwargs["discrepancy_id"],
                "run_id": kwargs["run_id"],
                "tenant_id": kwargs["tenant_id"],
                "type": kwargs["disc_type"],
                "description": kwargs["description"],
                "evidence": kwargs["evidence"],
                "status": "OPEN",
                "created_at": datetime.now(timezone.utc),
            }
        )

    def list_runs(self, tenant_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        return [r for r in self.runs if r["tenant_id"] == tenant_id][:limit]

    def list_discrepancies(self, tenant_id: str, *, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        return [
            d
            for d in self.discrepancies
            if d["tenant_id"] == tenant_id and (status is None or d["status"] == status)
        ][:limit]


class _FakeReportStore:
    def __init__(self) -> None:
        self.metadata: list[dict[str, Any]] = []

    def save_report_metadata(self, metadata: dict[str, Any]) -> None:
        self.metadata.append(dict(metadata))


class _FakeAuthStore:
    def __init__(self, rows: dict[str, dict[str, Any]]) -> None:
        self._rows = rows

    def get_active_api_key(self, key_id: str) -> dict[str, Any] | None:
        return self._rows.get(key_id)


def _signed_headers(
    key_record: ApiKeyRecord,
    method: str,
    path: str,
    body: bytes = b"",
    *,
    query_string: str = "",
    idem_key: str | None = None,
) -> dict[str, str]:
    ts = str(int(time.time()))
    nonce = f"n_{uuid.uuid4().hex}"
    sig = compute_hmac_signature(
        key_record.secret,
        ts,
        method,
        path,
        body,
        query_string=query_string,
        nonce=nonce,
    )
    headers = {
        "Content-Type": "application/json",
        "X-Rielx-Key": key_record.key_id,
        "X-Rielx-Timestamp": ts,
        "X-Rielx-Nonce": nonce,
        "X-Rielx-Signature": sig,
    }
    if idem_key:
        headers["Idempotency-Key"] = idem_key
    return headers


def test_injected_stores_normalize_fields_and_create_run_before_discrepancy():
    key = ApiKeyRecord("k_p03", "sec_p03", "DEVELOPER", "tenant_p03")
    auth_store = _FakeAuthStore(
        {
            "k_p03": {
                "key_id": "k_p03",
                "tenant_id": "tenant_p03",
                "secret_ciphertext": "ENC:sec_p03",
                "role": "DEVELOPER",
            }
        }
    )
    store = InMemoryEnterpriseStore()
    wh_store = _FakeWebhookStore()
    recon_store = _FakeReconStore()
    rep_store = _FakeReportStore()

    # Inyectamos entrega con last_error crudo, signature y created_at datetime
    wh_store.deliveries.append(
        {
            "delivery_id": "whd_1",
            "event_id": "evt_1",
            "endpoint_id": "whe_1",
            "tenant_id": "tenant_p03",
            "event_type": "payment.verified",
            "status": "RETRYABLE",
            "http_status": None,
            "attempt": 1,
            "last_error": "secret_internal_timeout_trace",
            "signature": "should_not_leak",
            "created_at": datetime.now(timezone.utc),
            "payload": {"event": "payment.verified"},
        }
    )

    app = create_dev_app(
        env="development",
        store=store,
        webhook_store=wh_store,
        recon_store=recon_store,
        report_store=rep_store,
        auth_store=auth_store,
        secret_decryptor=lambda ct: ct.removeprefix("ENC:"),
        adapters={"STELLAR": _FakeAdapter(verified=False, reason="AMOUNT_MISMATCH")},
    )
    client = app.test_client()

    # Crear PR
    pr_body = json.dumps(
        {
            "network": "STELLAR",
            "asset": "XLM",
            "amount": "20.00",
            "internal_reference": "INV-P03-1",
            "end_to_end_id": "E2E-P03-DISC",
            "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        }
    ).encode("utf-8")
    r_pr = client.post(
        "/v1/payment-requests",
        data=pr_body,
        headers=_signed_headers(key, "POST", "/v1/payment-requests", pr_body, idem_key="idem-p03-1"),
    )
    assert r_pr.status_code == 201

    # Verificar -> discrepancia crea run_id antes de record_discrepancy
    v_path = "/v1/payment-requests/E2E-P03-DISC/verify"
    v_body = json.dumps({"tx_hash": "tx_p03_disc"}).encode("utf-8")
    r_ver = client.post(v_path, data=v_body, headers=_signed_headers(key, "POST", v_path, v_body))
    assert r_ver.status_code == 422
    assert recon_store.call_order == ["save_run", "record_discrepancy"]

    # GET /v1/reconciliation/runs lee desde recon_store y normaliza created_at a ISO string
    r_runs = client.get(
        "/v1/reconciliation/runs",
        headers=_signed_headers(key, "GET", "/v1/reconciliation/runs"),
    )
    assert r_runs.status_code == 200
    runs = r_runs.get_json()["data"]
    assert len(runs) == 1
    assert isinstance(runs[0]["created_at"], str)

    # GET /v1/webhook-deliveries normaliza last_error->error sanitizado, created_at->ISO y omite signature
    r_del = client.get(
        "/v1/webhook-deliveries",
        headers=_signed_headers(key, "GET", "/v1/webhook-deliveries"),
    )
    assert r_del.status_code == 200
    dels = r_del.get_json()["data"]
    assert len(dels) == 1
    assert "signature" not in dels[0]
    assert "last_error" not in dels[0]
    assert dels[0]["error"] == "DELIVERY_ERROR"
    assert isinstance(dels[0]["created_at"], str)
    assert dels[0]["timestamp"] == dels[0]["created_at"]

    # GET /v1/reports guarda metadata en report_store y normaliza entregas
    qs = "category=WEBHOOK_DELIVERIES&format=json&period=month"
    r_rep = client.get(
        f"/v1/reports?{qs}",
        headers=_signed_headers(key, "GET", "/v1/reports", query_string=qs),
    )
    assert r_rep.status_code == 200
    assert len(rep_store.metadata) == 1
    assert rep_store.metadata[0]["tenant_id"] == "tenant_p03"
    assert rep_store.metadata[0]["category"] == "WEBHOOK_DELIVERIES"
    assert rep_store.metadata[0]["total_records"] == 1
    rep_row = r_rep.get_json()["data"][0]
    assert "signature" not in rep_row
    assert rep_row["error"] == "DELIVERY_ERROR"


def test_auth_store_requires_secret_decryptor():
    with pytest.raises(ValueError, match="secret_decryptor"):
        create_dev_app(env="development", auth_store=_FakeAuthStore({}))


@pytest.mark.skipif(
    not os.environ.get("RIELX_DEV_DATABASE_URL"),
    reason="RIELX_DEV_DATABASE_URL no configurado en esta sesión",
)
def test_live_postgres_end_to_end_and_tenant_isolation():
    from db_pool import create_connection_pool
    from secret_crypto import SecretKeyRing
    from tenant_auth_store import PostgresAuditStore, PostgresTenantAuthStore

    dsn = os.environ["RIELX_DEV_DATABASE_URL"]
    pool = create_connection_pool(dsn, min_size=1, max_size=4)
    try:
        tenant_a = f"t_p03_a_{uuid.uuid4().hex[:8]}"
        tenant_b = f"t_p03_b_{uuid.uuid4().hex[:8]}"
        key_a = ApiKeyRecord(f"k_a_{uuid.uuid4().hex[:8]}", f"sec_{uuid.uuid4().hex}", "DEVELOPER", tenant_a)
        key_b = ApiKeyRecord(f"k_b_{uuid.uuid4().hex[:8]}", f"sec_{uuid.uuid4().hex}", "DEVELOPER", tenant_b)
        key_ring = SecretKeyRing({"v1": os.urandom(32)}, active_version="v1")
        enc_a = key_ring.encrypt(key_a.secret)
        enc_b = key_ring.encrypt(key_b.secret)

        auth_store = PostgresTenantAuthStore(pool=pool, env="development", keyring=key_ring)
        audit_store = PostgresAuditStore(pool=pool, env="development")
        auth_store.create_tenant(tenant_id=tenant_a, name="Tenant A", environment="development")
        auth_store.create_tenant(tenant_id=tenant_b, name="Tenant B", environment="development")
        auth_store.create_api_key(
            key_id=key_a.key_id,
            tenant_id=tenant_a,
            key_prefix=key_a.key_id[:8],
            secret_ciphertext=enc_a.ciphertext,
            secret_nonce=enc_a.nonce,
            key_version=enc_a.key_version,
            encryption_alg=enc_a.encryption_alg,
            kms_key_ref=enc_a.kms_key_ref,
            role=key_a.role,
        )
        auth_store.create_api_key(
            key_id=key_b.key_id,
            tenant_id=tenant_b,
            key_prefix=key_b.key_id[:8],
            secret_ciphertext=enc_b.ciphertext,
            secret_nonce=enc_b.nonce,
            key_version=enc_b.key_version,
            encryption_alg=enc_b.encryption_alg,
            kms_key_ref=enc_b.kms_key_ref,
            role=key_b.role,
        )

        app = create_dev_app(
            env="development",
            pool=pool,
            key_ring=key_ring,
            adapters={"STELLAR": _FakeAdapter(verified=True)},
        )
        client = app.test_client()

        # Endpoint webhook en tenant_a
        wh_body = json.dumps({"url": "https://a.example/hook", "events": ["payment.verified"]}).encode("utf-8")
        assert (
            client.post(
                "/v1/webhook-endpoints",
                data=wh_body,
                headers=_signed_headers(key_a, "POST", "/v1/webhook-endpoints", wh_body),
            ).status_code
            == 201
        )

        # Crear PR en tenant_a y tenant_b
        for k, e2e in ((key_a, f"E2E-{tenant_a}"), (key_b, f"E2E-{tenant_b}")):
            pr_body = json.dumps(
                {
                    "network": "STELLAR",
                    "asset": "XLM",
                    "amount": "15.0000000",
                    "internal_reference": f"INV-{e2e}",
                    "end_to_end_id": e2e,
                    "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                }
            ).encode("utf-8")
            r = client.post(
                "/v1/payment-requests",
                data=pr_body,
                headers=_signed_headers(k, "POST", "/v1/payment-requests", pr_body, idem_key=f"idem-{e2e}"),
            )
            assert r.status_code == 201

        # Verificar PR de tenant_a -> crea payment_verifications + outbox + webhook_deliveries
        v_path = f"/v1/payment-requests/E2E-{tenant_a}/verify"
        v_body = json.dumps({"tx_hash": f"tx_{uuid.uuid4().hex}"}).encode("utf-8")
        r_ver = client.post(v_path, data=v_body, headers=_signed_headers(key_a, "POST", v_path, v_body))
        assert r_ver.status_code == 200

        # Aislamiento GET /v1/payment-requests
        ra = client.get("/v1/payment-requests", headers=_signed_headers(key_a, "GET", "/v1/payment-requests"))
        rb = client.get("/v1/payment-requests", headers=_signed_headers(key_b, "GET", "/v1/payment-requests"))
        assert [x["end_to_end_id"] for x in ra.get_json()["data"]] == [f"E2E-{tenant_a}"]
        assert [x["end_to_end_id"] for x in rb.get_json()["data"]] == [f"E2E-{tenant_b}"]

        # Reporte y audit_events en tenant_a
        qs = "category=PAYMENTS_VERIFIED&format=json&period=month"
        r_rep = client.get(
            f"/v1/reports?{qs}",
            headers=_signed_headers(key_a, "GET", "/v1/reports", query_string=qs),
        )
        assert r_rep.status_code == 200
        assert r_rep.get_json()["count"] == 1

        events_a = audit_store.list_events(tenant_a)
        assert any(e["action"] == "payment_request.created" for e in events_a)
        assert any(e["action"] == "payment.verified" for e in events_a)
    finally:
        pool.close()
