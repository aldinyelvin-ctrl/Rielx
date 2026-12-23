"""Pruebas unitarias de Fase 6: webhooks, conciliación solo lectura y reportes."""

from copy import deepcopy
from decimal import Decimal
import json

import pytest

from reconciliation_engine import run_reconciliation
from reports_center import build_report, export_report
from webhooks_engine import (
    WebhookEndpoint,
    create_delivery,
    retry_delivery,
    sign_webhook_payload,
    verify_webhook_signature,
)


def test_webhook_hmac_rotation_replay_and_retry():
    ep = WebhookEndpoint(
        id="ep_1",
        tenant_id="tenant_1",
        url="https://example.com/webhook",
        active_secret="sec_new",
        previous_secret="sec_old",
    )
    delivery = create_delivery(
        endpoint_id=ep.id,
        event_type="payment.confirmed",
        payload={"tx_hash": "A" * 64, "amount": "50.00"},
        now_seconds=1_700_000_000,
    )
    raw = json.dumps(delivery.payload).encode("utf-8")
    ts = "1700000000"

    sig_new = sign_webhook_payload("sec_new", delivery.event_id, ts, raw)
    sig_old = sign_webhook_payload("sec_old", delivery.event_id, ts, raw)

    assert verify_webhook_signature(
        ep,
        event_id=delivery.event_id,
        timestamp=ts,
        payload_bytes=raw,
        signature=sig_new,
        now_seconds=1_700_000_050,
    )
    assert verify_webhook_signature(
        ep,
        event_id=delivery.event_id,
        timestamp=ts,
        payload_bytes=raw,
        signature=sig_old,
        now_seconds=1_700_000_050,
    )
    # Replay fuera de ventana
    assert not verify_webhook_signature(
        ep,
        event_id=delivery.event_id,
        timestamp=ts,
        payload_bytes=raw,
        signature=sig_new,
        now_seconds=1_700_001_000,
    )

    retried = retry_delivery(delivery)
    assert retried.event_id == delivery.event_id
    assert retried.payload == delivery.payload
    assert retried.attempt == 2


def test_reconciliation_is_strictly_read_only():
    detected = [{"tx_hash": "tx1", "request_id": "req1"}, {"tx_hash": "tx2", "request_id": None}]
    verified = [{"tx_hash": "tx1"}]
    requests = [{"id": "req1"}]
    internal = [{"tx_hash": "tx1"}]
    notifications = []

    snap = (
        deepcopy(detected),
        deepcopy(verified),
        deepcopy(requests),
        deepcopy(internal),
        deepcopy(notifications),
    )

    run = run_reconciliation(
        detected_payments=detected,
        verified_payments=verified,
        payment_requests=requests,
        internal_records=internal,
        notifications=notifications,
    )

    assert (detected, verified, requests, internal, notifications) == snap
    types = {d.type for d in run.discrepancies}
    assert "MISSING_NOTIFICATION" in types
    assert "UNASSOCIATED_PAYMENT" in types
    assert all(d.status == "OPEN" for d in run.discrepancies)


def test_reports_center_exports_and_rejects_float():
    records = [{"tx_hash": "tx1", "amount": Decimal("12.340000"), "asset": "RLUSD"}]
    report = build_report(
        category="PAYMENTS_VERIFIED",
        records=records,
        period_start="2026-12-01",
        period_end="2026-12-31",
    )

    assert b'"12.340000"' in export_report(report, "JSON")
    assert b"tx1,12.340000,RLUSD" in export_report(report, "CSV")
    assert b"RIELX REPORT: PAYMENTS_VERIFIED" in export_report(report, "TXT")
    assert export_report(report, "PDF").startswith(b"%PDF-1.4")

    with pytest.raises(ValueError, match="float"):
        build_report(
            category="PAYMENTS_VERIFIED",
            records=[{"amount": 12.34}],
            period_start="2026-12-01",
            period_end="2026-12-31",
        )
