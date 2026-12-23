"""Pruebas negativas de seguridad P0-2: HMAC, roles, anti-replay y aislamiento multi-tenant."""

from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from blockchain_adapter_contract import (
    MultiProviderVerificationResult,
    ProviderVerification,
)
from dev_server import create_dev_app
from enterprise_auth import (
    PUBLIC_UNAUTHORIZED_MESSAGE,
    ApiKeyRecord,
    InMemoryReplayCache,
    compute_hmac_signature,
)


class _DiscrepancyAdapter:
    """Adaptador fake que provoca una discrepancia para probar aislamiento en /discrepancies."""

    network = "STELLAR"

    def __init__(self, *, should_raise: Exception | None = None, verify_ok: bool = False):
        self._should_raise = should_raise
        self._verify_ok = verify_ok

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
        if self._should_raise is not None:
            raise self._should_raise
        if self._verify_ok:
            return MultiProviderVerificationResult(
                verified=True,
                network="STELLAR",
                asset_id=asset_id,
                tx_hash=tx_hash,
                discrepancy_detected=False,
                discrepancy_reason=None,
                provider_results=(
                    ProviderVerification(
                        provider_name="fake",
                        verified=True,
                        tx_hash=tx_hash,
                        delivered_amount=expected_amount,
                        ledger_index=123,
                        raw_status="SUCCESS",
                    ),
                ),
            )
        return MultiProviderVerificationResult(
            verified=False,
            network="STELLAR",
            asset_id=asset_id,
            tx_hash=tx_hash,
            discrepancy_detected=True,
            discrepancy_reason="AMOUNT_MISMATCH",
            provider_results=(
                ProviderVerification(
                    provider_name="fake",
                    verified=False,
                    tx_hash=tx_hash,
                    delivered_amount="1.00",
                    ledger_index=123,
                    raw_status="MISMATCH",
                ),
            ),
        )


def _keys() -> dict[str, ApiKeyRecord]:
    return {
        "key_a_owner": ApiKeyRecord("key_a_owner", "secret_a_owner_123456", "OWNER", "tenant_a"),
        "key_a_finance": ApiKeyRecord("key_a_finance", "secret_a_fin_123456", "FINANCE", "tenant_a"),
        "key_a_viewer": ApiKeyRecord("key_a_viewer", "secret_a_view_123456", "VIEWER", "tenant_a"),
        "key_a_dev": ApiKeyRecord("key_a_dev", "secret_a_dev_123456", "DEVELOPER", "tenant_a"),
        "key_b_owner": ApiKeyRecord("key_b_owner", "secret_b_owner_123456", "OWNER", "tenant_b"),
    }


def _signed_headers(
    key_record: ApiKeyRecord,
    method: str,
    path: str,
    body: bytes = b"",
    *,
    query_string: str = "",
    timestamp: str | None = None,
    nonce: str | None = None,
    include_nonce: bool = True,
    extra: dict[str, str] | None = None,
) -> dict[str, str]:
    ts = timestamp if timestamp is not None else str(int(time.time()))
    actual_nonce = (
        nonce
        if nonce is not None
        else (f"n_{uuid.uuid4().hex}" if include_nonce else None)
    )
    sig = compute_hmac_signature(
        key_record.secret,
        ts,
        method,
        path,
        body,
        query_string=query_string,
        nonce=actual_nonce,
    )
    headers = {
        "Content-Type": "application/json",
        "X-Rielx-Key": key_record.key_id,
        "X-Rielx-Timestamp": ts,
        "X-Rielx-Signature": sig,
    }
    if actual_nonce is not None:
        headers["X-Rielx-Nonce"] = actual_nonce
    if extra:
        headers.update(extra)
    return headers


def _future_iso() -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()


def _create_pr(client, key: ApiKeyRecord, ref: str, *, e2e: str, tenant_override: str | None = None):
    payload: dict[str, object] = {
        "network": "STELLAR",
        "asset": "XLM",
        "amount": "10.00",
        "internal_reference": ref,
        "end_to_end_id": e2e,
        "expires_at": _future_iso(),
    }
    if tenant_override is not None:
        payload["tenant_id"] = tenant_override
    body = json.dumps(payload).encode("utf-8")
    headers = _signed_headers(
        key,
        "POST",
        "/v1/payment-requests",
        body,
        extra={"Idempotency-Key": f"idem_{uuid.uuid4().hex}"},
    )
    return client.post("/v1/payment-requests", data=body, headers=headers)


ALL_V1_ENDPOINTS = [
    ("GET", "/v1/payment-requests"),
    ("POST", "/v1/payment-requests"),
    ("POST", "/v1/payment-requests/E2E-DOES-NOT-EXIST/verify"),
    ("GET", "/v1/webhook-endpoints"),
    ("POST", "/v1/webhook-endpoints"),
    ("GET", "/v1/webhook-deliveries"),
    ("GET", "/v1/reconciliation/runs"),
    ("GET", "/v1/reconciliation/discrepancies"),
    ("GET", "/v1/reports"),
]


@pytest.mark.parametrize("method,path", ALL_V1_ENDPOINTS)
def test_all_v1_endpoints_reject_missing_headers(method: str, path: str):
    keys = _keys()
    app = create_dev_app(env="development", key_lookup=keys.get)
    client = app.test_client()

    resp = client.open(path, method=method)
    assert resp.status_code == 401
    data = resp.get_json()
    assert data["error"]["code"] == "UNAUTHORIZED"
    assert data["error"]["message"] == PUBLIC_UNAUTHORIZED_MESSAGE


@pytest.mark.parametrize("method,path", ALL_V1_ENDPOINTS)
def test_all_v1_endpoints_reject_key_without_signature(method: str, path: str):
    keys = _keys()
    app = create_dev_app(env="development", key_lookup=keys.get)
    client = app.test_client()

    resp = client.open(path, method=method, headers={"X-Rielx-Key": "key_a_owner"})
    assert resp.status_code == 401
    data = resp.get_json()
    assert data["error"]["code"] == "UNAUTHORIZED"
    assert data["error"]["message"] == PUBLIC_UNAUTHORIZED_MESSAGE


def test_unknown_key_and_bad_signature_return_identical_401_message():
    keys = _keys()
    app = create_dev_app(env="development", key_lookup=keys.get)
    client = app.test_client()

    unknown_headers = {
        "X-Rielx-Key": "key_does_not_exist",
        "X-Rielx-Timestamp": str(int(time.time())),
        "X-Rielx-Signature": "0" * 64,
    }
    bad_sig_headers = {
        "X-Rielx-Key": "key_a_owner",
        "X-Rielx-Timestamp": str(int(time.time())),
        "X-Rielx-Signature": "0" * 64,
    }

    r1 = client.get("/v1/payment-requests", headers=unknown_headers)
    r2 = client.get("/v1/payment-requests", headers=bad_sig_headers)
    assert r1.status_code == 401
    assert r2.status_code == 401
    assert r1.get_json()["error"]["message"] == r2.get_json()["error"]["message"]
    assert r1.get_json()["error"]["message"] == PUBLIC_UNAUTHORIZED_MESSAGE


@pytest.mark.parametrize(
    "bad_ts",
    [
        "offset_-301",
        "offset_+301",
        " 1700000000 ",
        "+1700000000",
        "not_a_number",
    ],
)
def test_timestamp_window_and_canonical_format(bad_ts: str):
    keys = _keys()
    app = create_dev_app(env="development", key_lookup=keys.get)
    client = app.test_client()

    now = int(time.time())
    if bad_ts == "offset_-301":
        ts = str(now - 301)
    elif bad_ts == "offset_+301":
        ts = str(now + 301)
    else:
        ts = bad_ts

    headers = _signed_headers(keys["key_a_owner"], "GET", "/v1/payment-requests", timestamp=ts)
    resp = client.get("/v1/payment-requests", headers=headers)
    assert resp.status_code == 401
    assert resp.get_json()["error"]["message"] == PUBLIC_UNAUTHORIZED_MESSAGE


def test_tampered_method_path_body_or_query_string_rejected():
    keys = _keys()
    app = create_dev_app(env="development", key_lookup=keys.get)
    client = app.test_client()
    key = keys["key_a_owner"]

    # Método alterado
    h_method = _signed_headers(key, "POST", "/v1/payment-requests")
    assert client.get("/v1/payment-requests", headers=h_method).status_code == 401

    # Ruta alterada
    h_path = _signed_headers(key, "GET", "/v1/webhook-endpoints")
    assert client.get("/v1/payment-requests", headers=h_path).status_code == 401

    # Cuerpo alterado
    signed_body = b'{"url":"https://example.com/hook","events":["payment.verified"]}'
    tampered_body = b'{"url":"https://evil.example/hook","events":["payment.verified"]}'
    h_body = _signed_headers(key, "POST", "/v1/webhook-endpoints", signed_body)
    assert client.post("/v1/webhook-endpoints", data=tampered_body, headers=h_body).status_code == 401

    # Query string alterado
    h_qs = _signed_headers(
        key,
        "GET",
        "/v1/reports",
        query_string="category=PAYMENTS_RECEIVED&format=json&period=month",
    )
    assert (
        client.get(
            "/v1/reports?category=DISCREPANCIES&format=csv&period=month",
            headers=h_qs,
        ).status_code
        == 401
    )

    # Mismo query string en distinto orden es válido (canonicalización)
    h_qs_ok = _signed_headers(
        key,
        "GET",
        "/v1/reports",
        query_string="period=month&format=json&category=PAYMENTS_RECEIVED",
    )
    assert (
        client.get(
            "/v1/reports?category=PAYMENTS_RECEIVED&format=json&period=month",
            headers=h_qs_ok,
        ).status_code
        == 200
    )


def test_replay_protection_with_nonce_and_without_nonce():
    keys = _keys()
    cache = InMemoryReplayCache()
    app = create_dev_app(env="development", key_lookup=keys.get, replay_cache=cache)
    client = app.test_client()
    key = keys["key_a_owner"]

    # Replay con nonce
    h_nonce = _signed_headers(key, "GET", "/v1/payment-requests", nonce="fixed_nonce_001")
    assert client.get("/v1/payment-requests", headers=h_nonce).status_code == 200
    r_replay = client.get("/v1/payment-requests", headers=h_nonce)
    assert r_replay.status_code == 401
    assert r_replay.get_json()["error"]["message"] == PUBLIC_UNAUTHORIZED_MESSAGE

    # Replay sin nonce (deduplicación por firma)
    h_sig = _signed_headers(key, "GET", "/v1/payment-requests", include_nonce=False)
    assert client.get("/v1/payment-requests", headers=h_sig).status_code == 200
    r_replay_sig = client.get("/v1/payment-requests", headers=h_sig)
    assert r_replay_sig.status_code == 401
    assert r_replay_sig.get_json()["error"]["message"] == PUBLIC_UNAUTHORIZED_MESSAGE


def test_sandbox_requires_nonce():
    keys = _keys()
    app = create_dev_app(env="sandbox", key_lookup=keys.get)
    client = app.test_client()
    key = keys["key_a_owner"]

    h_no_nonce = _signed_headers(key, "GET", "/v1/payment-requests", include_nonce=False)
    assert client.get("/v1/payment-requests", headers=h_no_nonce).status_code == 401

    h_with_nonce = _signed_headers(key, "GET", "/v1/payment-requests", nonce="sbx_nonce_1")
    assert client.get("/v1/payment-requests", headers=h_with_nonce).status_code == 200


def test_roles_enforcement_viewer_and_finance():
    keys = _keys()
    app = create_dev_app(env="development", key_lookup=keys.get)
    client = app.test_client()

    viewer = keys["key_a_viewer"]
    finance = keys["key_a_finance"]
    dev = keys["key_a_dev"]

    # VIEWER rechazado en todos los POST
    pr_body = json.dumps(
        {
            "network": "STELLAR",
            "asset": "XLM",
            "amount": "5.00",
            "internal_reference": "ref-v",
            "expires_at": _future_iso(),
        }
    ).encode("utf-8")
    assert (
        client.post(
            "/v1/payment-requests",
            data=pr_body,
            headers=_signed_headers(
                viewer, "POST", "/v1/payment-requests", pr_body, extra={"Idempotency-Key": "idem-v"}
            ),
        ).status_code
        == 403
    )

    verify_body = json.dumps({"tx_hash": "abc"}).encode("utf-8")
    assert (
        client.post(
            "/v1/payment-requests/E2E-1/verify",
            data=verify_body,
            headers=_signed_headers(viewer, "POST", "/v1/payment-requests/E2E-1/verify", verify_body),
        ).status_code
        == 403
    )

    wh_body = json.dumps({"url": "https://example.com/wh", "events": ["payment.verified"]}).encode("utf-8")
    assert (
        client.post(
            "/v1/webhook-endpoints",
            data=wh_body,
            headers=_signed_headers(viewer, "POST", "/v1/webhook-endpoints", wh_body),
        ).status_code
        == 403
    )

    # FINANCE excluido de crear webhooks
    assert (
        client.post(
            "/v1/webhook-endpoints",
            data=wh_body,
            headers=_signed_headers(finance, "POST", "/v1/webhook-endpoints", wh_body),
        ).status_code
        == 403
    )

    # DEVELOPER sí puede crear webhooks
    assert (
        client.post(
            "/v1/webhook-endpoints",
            data=wh_body,
            headers=_signed_headers(dev, "POST", "/v1/webhook-endpoints", wh_body),
        ).status_code
        == 201
    )

    # VIEWER sí puede leer GET /v1/*
    for path in (
        "/v1/payment-requests",
        "/v1/webhook-endpoints",
        "/v1/webhook-deliveries",
        "/v1/reconciliation/runs",
        "/v1/reconciliation/discrepancies",
        "/v1/reports",
    ):
        assert (
            client.get(path, headers=_signed_headers(viewer, "GET", path)).status_code == 200
        )


def test_strict_multi_tenant_isolation_across_all_endpoints_and_reports():
    keys = _keys()
    # Creamos una app donde /verify dispara webhook y otra con discrepancia
    app = create_dev_app(
        env="development",
        key_lookup=keys.get,
        adapters={"STELLAR": _DiscrepancyAdapter(verify_ok=False)},
        webhook_sender=lambda url, headers, body: (_ for _ in ()).throw(RuntimeError("secret_internal_dns_boom")),
    )
    client = app.test_client()
    key_a = keys["key_a_owner"]
    key_b = keys["key_b_owner"]

    # tenant_a crea payment_request intentando inyectar tenant_b en el body
    r_pr_a = _create_pr(client, key_a, "ref-a", e2e="E2E-TENANT-A", tenant_override="tenant_b")
    assert r_pr_a.status_code == 201
    assert r_pr_a.get_json()["data"]["tenant_id"] == "tenant_a"

    # tenant_b crea payment_request propia
    r_pr_b = _create_pr(client, key_b, "ref-b", e2e="E2E-TENANT-B")
    assert r_pr_b.status_code == 201
    assert r_pr_b.get_json()["data"]["tenant_id"] == "tenant_b"

    # tenant_a registra webhook
    wh_a = json.dumps({"url": "https://a.example/hook", "events": ["payment.verified"]}).encode("utf-8")
    assert (
        client.post(
            "/v1/webhook-endpoints",
            data=wh_a,
            headers=_signed_headers(key_a, "POST", "/v1/webhook-endpoints", wh_a),
        ).status_code
        == 201
    )

    # tenant_b registra webhook
    wh_b = json.dumps({"url": "https://b.example/hook", "events": ["payment.verified"]}).encode("utf-8")
    assert (
        client.post(
            "/v1/webhook-endpoints",
            data=wh_b,
            headers=_signed_headers(key_b, "POST", "/v1/webhook-endpoints", wh_b),
        ).status_code
        == 201
    )

    # Generar discrepancia en tenant_b
    vb = json.dumps({"tx_hash": "tx_b_mismatch"}).encode("utf-8")
    assert (
        client.post(
            "/v1/payment-requests/E2E-TENANT-B/verify",
            data=vb,
            headers=_signed_headers(key_b, "POST", "/v1/payment-requests/E2E-TENANT-B/verify", vb),
        ).status_code
        == 422
    )

    # GET /v1/payment-requests ignorando ?tenant_id=tenant_b
    r_list_a = client.get(
        "/v1/payment-requests?tenant_id=tenant_b",
        headers=_signed_headers(key_a, "GET", "/v1/payment-requests", query_string="tenant_id=tenant_b"),
    )
    assert r_list_a.status_code == 200
    assert [x["end_to_end_id"] for x in r_list_a.get_json()["data"]] == ["E2E-TENANT-A"]

    # GET /v1/webhook-endpoints aislado
    r_wh_a = client.get(
        "/v1/webhook-endpoints",
        headers=_signed_headers(key_a, "GET", "/v1/webhook-endpoints"),
    )
    assert r_wh_a.status_code == 200
    assert [x["url"] for x in r_wh_a.get_json()["data"]] == ["https://a.example/hook"]

    # GET /v1/reconciliation/discrepancies aislado
    r_disc_a = client.get(
        "/v1/reconciliation/discrepancies",
        headers=_signed_headers(key_a, "GET", "/v1/reconciliation/discrepancies"),
    )
    assert r_disc_a.status_code == 200
    assert r_disc_a.get_json()["count"] == 0

    r_disc_b = client.get(
        "/v1/reconciliation/discrepancies",
        headers=_signed_headers(key_b, "GET", "/v1/reconciliation/discrepancies"),
    )
    assert r_disc_b.status_code == 200
    assert r_disc_b.get_json()["count"] == 1

    # GET /v1/reports (JSON y CSV) aislado
    qs_json = "category=PAYMENTS_RECEIVED&format=json&period=month&tenant_id=tenant_b"
    r_rep_json = client.get(
        f"/v1/reports?{qs_json}",
        headers=_signed_headers(key_a, "GET", "/v1/reports", query_string=qs_json),
    )
    assert r_rep_json.status_code == 200
    assert [x["end_to_end_id"] for x in r_rep_json.get_json()["data"]] == ["E2E-TENANT-A"]

    qs_csv = "category=PAYMENTS_RECEIVED&format=csv&period=month&tenant_id=tenant_b"
    r_rep_csv = client.get(
        f"/v1/reports?{qs_csv}",
        headers=_signed_headers(key_a, "GET", "/v1/reports", query_string=qs_csv),
    )
    assert r_rep_csv.status_code == 200
    csv_text = r_rep_csv.get_data(as_text=True)
    assert "E2E-TENANT-A" in csv_text
    assert "E2E-TENANT-B" not in csv_text

    # POST /verify cross-tenant devuelve 404 indistinguible de inexistente
    body_verify = json.dumps({"tx_hash": "tx_probe"}).encode("utf-8")
    r_cross = client.post(
        "/v1/payment-requests/E2E-TENANT-B/verify",
        data=body_verify,
        headers=_signed_headers(key_a, "POST", "/v1/payment-requests/E2E-TENANT-B/verify", body_verify),
    )
    r_missing = client.post(
        "/v1/payment-requests/E2E-MISSING-X/verify",
        data=body_verify,
        headers=_signed_headers(key_a, "POST", "/v1/payment-requests/E2E-MISSING-X/verify", body_verify),
    )
    assert r_cross.status_code == 404
    assert r_missing.status_code == 404
    assert r_cross.get_json()["error"]["code"] == r_missing.get_json()["error"]["code"] == "NOT_FOUND"


def test_webhook_deliveries_do_not_expose_raw_exception_or_signature():
    keys = _keys()
    app = create_dev_app(
        env="development",
        key_lookup=keys.get,
        adapters={"STELLAR": _DiscrepancyAdapter(verify_ok=True)},
        webhook_sender=lambda url, headers, body: (_ for _ in ()).throw(
            RuntimeError("INTERNAL_SECRET_HOSTNAME_LEAK")
        ),
    )
    client = app.test_client()
    key_a = keys["key_a_owner"]

    assert _create_pr(client, key_a, "ref-w", e2e="E2E-WH-A").status_code == 201
    wh_body = json.dumps({"url": "https://a.example/hook", "events": ["payment.verified"]}).encode("utf-8")
    assert (
        client.post(
            "/v1/webhook-endpoints",
            data=wh_body,
            headers=_signed_headers(key_a, "POST", "/v1/webhook-endpoints", wh_body),
        ).status_code
        == 201
    )

    v_body = json.dumps({"tx_hash": "tx_ok"}).encode("utf-8")
    r_v = client.post(
        "/v1/payment-requests/E2E-WH-A/verify",
        data=v_body,
        headers=_signed_headers(key_a, "POST", "/v1/payment-requests/E2E-WH-A/verify", v_body),
    )
    assert r_v.status_code == 200

    r_del = client.get(
        "/v1/webhook-deliveries",
        headers=_signed_headers(key_a, "GET", "/v1/webhook-deliveries"),
    )
    assert r_del.status_code == 200
    items = r_del.get_json()["data"]
    assert len(items) == 1
    assert "signature" not in items[0]
    assert items[0]["error"] == "DELIVERY_ERROR"
    assert "INTERNAL_SECRET_HOSTNAME_LEAK" not in json.dumps(items)


def test_verify_unexpected_adapter_error_returns_generic_503():
    keys = _keys()
    app = create_dev_app(
        env="development",
        key_lookup=keys.get,
        adapters={"STELLAR": _DiscrepancyAdapter(should_raise=RuntimeError("RPC_TOKEN_LEAK_XYZ"))},
    )
    client = app.test_client()
    key_a = keys["key_a_owner"]

    assert _create_pr(client, key_a, "ref-err", e2e="E2E-ERR-503").status_code == 201
    v_body = json.dumps({"tx_hash": "tx_boom"}).encode("utf-8")
    r = client.post(
        "/v1/payment-requests/E2E-ERR-503/verify",
        data=v_body,
        headers=_signed_headers(key_a, "POST", "/v1/payment-requests/E2E-ERR-503/verify", v_body),
    )
    assert r.status_code == 503
    payload = r.get_json()
    assert payload["error"]["code"] == "VERIFICATION_ERROR"
    assert "RPC_TOKEN_LEAK_XYZ" not in json.dumps(payload)


def test_cors_allows_x_rielx_nonce_header():
    keys = _keys()
    app = create_dev_app(env="development", key_lookup=keys.get)
    client = app.test_client()

    r = client.options(
        "/v1/payment-requests",
        headers={
            "Origin": "http://127.0.0.1:8080",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "X-Rielx-Nonce",
        },
    )
    assert "X-Rielx-Nonce" in r.headers.get("Access-Control-Allow-Headers", "")
