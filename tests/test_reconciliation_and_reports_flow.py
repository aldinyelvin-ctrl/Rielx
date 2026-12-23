"""Pruebas de Conciliación de solo lectura y Centro de Reportes (períodos y CSV/JSON)."""

from datetime import datetime, timedelta, timezone
import json
import time
import uuid

from dev_server import create_dev_app
from enterprise_auth import ApiKeyRecord, compute_hmac_signature
from stellar_adapter import StellarAdapter

KEY_ID = "rec_rep_key"
SECRET = "rec_rep_secret_only"


def _lookup(key_id: str):
    if key_id == KEY_ID:
        return ApiKeyRecord(KEY_ID, SECRET, "DEVELOPER", "tenant_local_dev")
    return None


def _sign(
    method: str,
    path: str,
    body: dict | None = None,
    idem_key: str | None = None,
    *,
    query_string: str = "",
) -> dict[str, str]:
    raw = b"" if body is None else json.dumps(body).encode("utf-8")
    ts = str(int(time.time()))
    nonce = f"n_{uuid.uuid4().hex}"
    sig = compute_hmac_signature(
        SECRET, ts, method, path, raw, query_string=query_string, nonce=nonce
    )
    headers = {
        "X-Rielx-Key": KEY_ID,
        "X-Rielx-Timestamp": ts,
        "X-Rielx-Nonce": nonce,
        "X-Rielx-Signature": sig,
    }
    if body is not None:
        headers["Content-Type"] = "application/json"
    if idem_key:
        headers["Idempotency-Key"] = idem_key
    return headers


def test_reconciliation_discrepancies_read_only_and_auth():
    stellar = StellarAdapter(
        env="sandbox",
        http_fetcher=lambda _u: {
            "successful": True,
            "ledger": 400,
            "destination": "GDEST",
            "asset_type": "native",
            "amount": "9.1234567",
        },
    )
    app = create_dev_app(env="sandbox", key_lookup=_lookup, adapters={"STELLAR": stellar})
    client = app.test_client()

    # Sin firma -> 401
    assert client.get("/v1/reconciliation/discrepancies").status_code == 401

    future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    pr_body = {
        "network": "STELLAR",
        "asset": "XLM",
        "amount": "10.0000000",
        "internal_reference": "INV-DISC-1",
        "expires_at": future,
    }
    e2e = client.post(
        "/v1/payment-requests",
        data=json.dumps(pr_body),
        headers=_sign("POST", "/v1/payment-requests", pr_body, "idem-disc-1"),
    ).get_json()["data"]["end_to_end_id"]

    # Verificación con monto menor -> 422 AMOUNT_MISMATCH + crea discrepancia OPEN
    v_path = f"/v1/payment-requests/{e2e}/verify"
    v_body = {"tx_hash": "tx_disc_short", "destination": "GDEST"}
    assert client.post(v_path, data=json.dumps(v_body), headers=_sign("POST", v_path, v_body)).status_code == 422

    # Consultar discrepancias (solo lectura, con HMAC)
    disc_resp = client.get(
        "/v1/reconciliation/discrepancies",
        headers=_sign("GET", "/v1/reconciliation/discrepancies"),
    )
    assert disc_resp.status_code == 200
    items = disc_resp.get_json()["data"]
    assert len(items) == 1
    assert items[0]["type"] == "AMOUNT_MISMATCH"
    assert items[0]["status"] == "OPEN"
    assert items[0]["expected_amount"] == "10.0000000"
    assert items[0]["received_amount"] == "9.1234567"

    # El pago sigue en PENDING (solo lectura)
    pr_list = client.get(
        "/v1/payment-requests",
        headers=_sign("GET", "/v1/payment-requests"),
    ).get_json()["data"]
    assert pr_list[0]["status"] == "PENDING"


def test_reports_periods_filtering_csv_json_and_validation():
    app = create_dev_app(env="development", key_lookup=_lookup)
    client = app.test_client()
    today = datetime.now(timezone.utc).date()
    future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()

    pr_body = {
        "network": "XRPL",
        "asset": "XRP",
        "amount": "55.123456",
        "internal_reference": "INV-REP-1",
        "expires_at": future,
    }
    client.post(
        "/v1/payment-requests",
        data=json.dumps(pr_body),
        headers=_sign("POST", "/v1/payment-requests", pr_body, "idem-rep-1"),
    )

    # JSON day/week/month incluyen el registro de hoy con monto exacto
    for period in ("day", "week", "month"):
        qs = f"category=PAYMENTS_RECEIVED&format=json&period={period}"
        r = client.get(
            f"/v1/reports?{qs}",
            headers=_sign("GET", "/v1/reports", query_string=qs),
        )
        assert r.status_code == 200
        body = r.get_json()
        assert body["period"] == period
        assert body["count"] == 1
        assert body["rows"][0]["amount"] == "55.123456"

    # Rango personalizado excluye registro fuera de rango
    old_from = (today - timedelta(days=20)).isoformat()
    old_to = (today - timedelta(days=10)).isoformat()
    qs_old = f"category=PAYMENTS_RECEIVED&format=json&period=custom&date_from={old_from}&date_to={old_to}"
    r_old = client.get(
        f"/v1/reports?{qs_old}",
        headers=_sign("GET", "/v1/reports", query_string=qs_old),
    )
    assert r_old.status_code == 200
    assert r_old.get_json()["count"] == 0

    # Descarga CSV con Content-Type y Content-Disposition
    today_str = today.isoformat()
    qs_csv = f"category=PAYMENTS_RECEIVED&format=csv&period=custom&date_from={today_str}&date_to={today_str}"
    r_csv = client.get(
        f"/v1/reports?{qs_csv}",
        headers=_sign("GET", "/v1/reports", query_string=qs_csv),
    )
    assert r_csv.status_code == 200
    assert "text/csv" in r_csv.headers.get("Content-Type", "")
    assert "attachment" in r_csv.headers.get("Content-Disposition", "")
    assert b"55.123456" in r_csv.data

    # date_from > date_to -> 422 INVALID_DATE_RANGE
    qs_bad = f"category=PAYMENTS_RECEIVED&format=json&period=custom&date_from={today_str}&date_to={old_to}"
    r_bad = client.get(
        f"/v1/reports?{qs_bad}",
        headers=_sign("GET", "/v1/reports", query_string=qs_bad),
    )
    assert r_bad.status_code == 422
    assert r_bad.get_json()["error"]["code"] == "INVALID_DATE_RANGE"

    # Falta fecha en custom -> 422 INVALID_DATE_RANGE
    qs_miss = "category=PAYMENTS_RECEIVED&format=json&period=custom"
    r_miss = client.get(
        f"/v1/reports?{qs_miss}",
        headers=_sign("GET", "/v1/reports", query_string=qs_miss),
    )
    assert r_miss.status_code == 422
    assert r_miss.get_json()["error"]["code"] == "INVALID_DATE_RANGE"
