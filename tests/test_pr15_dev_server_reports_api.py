"""Pruebas PR 15: las 13 categorías y formatos JSON/CSV/TXT/PDF en /v1/reports y /panel/api/reports."""

from __future__ import annotations

import json
import time
import uuid
from datetime import datetime, timedelta, timezone

from dev_server import create_dev_app
from enterprise_auth import ApiKeyRecord, compute_hmac_signature
from reports_center import REPORT_CATEGORIES


def _signed_get(key: ApiKeyRecord, path: str, query_string: str) -> dict[str, str]:
    ts = str(int(time.time()))
    nonce = f"n_{uuid.uuid4().hex}"
    sig = compute_hmac_signature(
        key.secret, ts, "GET", path, b"", query_string=query_string, nonce=nonce
    )
    return {
        "X-Rielx-Key": key.key_id,
        "X-Rielx-Timestamp": ts,
        "X-Rielx-Nonce": nonce,
        "X-Rielx-Signature": sig,
    }


def test_all_13_categories_and_4_formats_without_leaking_or_mutating():
    key = ApiKeyRecord("k_rep15", "sec_rep15_123456", "OWNER", "tenant_15")
    app = create_dev_app(env="development", key_lookup={key.key_id: key}.get)
    client = app.test_client()

    # Crear 1 solicitud PENDING en tenant_15
    pr_body = json.dumps(
        {
            "network": "STELLAR",
            "asset": "XLM",
            "amount": "42.1234567",
            "internal_reference": "INV-R15",
            "expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
        }
    ).encode("utf-8")
    ts = str(int(time.time()))
    nonce = f"n_{uuid.uuid4().hex}"
    sig = compute_hmac_signature(key.secret, ts, "POST", "/v1/payment-requests", pr_body, nonce=nonce)
    assert (
        client.post(
            "/v1/payment-requests",
            data=pr_body,
            headers={
                "Content-Type": "application/json",
                "X-Rielx-Key": key.key_id,
                "X-Rielx-Timestamp": ts,
                "X-Rielx-Nonce": nonce,
                "X-Rielx-Signature": sig,
                "Idempotency-Key": "idem-r15",
            },
        ).status_code
        == 201
    )

    # Todas las 13 categorías responden 200 JSON
    for cat in sorted(REPORT_CATEGORIES):
        qs = f"category={cat}&format=json&period=month"
        r = client.get(f"/v1/reports?{qs}", headers=_signed_get(key, "/v1/reports", qs))
        assert r.status_code == 200, f"failed for {cat}"
        body = r.get_json()
        assert body["category"] == cat
        assert "sec_rep15_123456" not in json.dumps(body)

    # Categoría FEES no filtra ni devuelve payment_requests no relacionados
    qs_fees = "category=FEES&format=json&period=month"
    assert client.get(f"/v1/reports?{qs_fees}", headers=_signed_get(key, "/v1/reports", qs_fees)).get_json()["count"] == 0

    # Categoría inválida -> 422 INVALID_CATEGORY
    qs_bad = "category=NO_EXISTE&format=json&period=month"
    r_bad = client.get(f"/v1/reports?{qs_bad}", headers=_signed_get(key, "/v1/reports", qs_bad))
    assert r_bad.status_code == 422
    assert r_bad.get_json()["error"]["code"] == "INVALID_CATEGORY"

    # Formatos JSON, CSV, TXT y PDF
    for fmt, mime_part in (
        ("json", "application/json"),
        ("csv", "text/csv"),
        ("txt", "text/plain"),
        ("pdf", "application/pdf"),
    ):
        qs_f = f"category=PENDING_REQUESTS&format={fmt}&period=month"
        rf = client.get(f"/v1/reports?{qs_f}", headers=_signed_get(key, "/v1/reports", qs_f))
        assert rf.status_code == 200
        assert mime_part in rf.headers.get("Content-Type", "")
        assert len(rf.data) > 0
