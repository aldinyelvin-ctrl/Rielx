"""Pruebas PR 3: reconciliation_worker.py (idempotencia, tenant isolation, solo lectura)."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from reconciliation_worker import ReconciliationWorker


class _FakeEnterpriseStore:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows
        self.calls: list[tuple[str, int]] = []

    def list_payment_requests(self, tenant_id: str, *, limit: int = 100, **_kwargs):
        self.calls.append((tenant_id, limit))
        return [r for r in self._rows if r["tenant_id"] == tenant_id][:limit]


class _FakeWebhookStore:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows
        self.calls: list[tuple[str, int]] = []

    def list_deliveries(self, tenant_id: str, *, limit: int = 100, **_kwargs):
        self.calls.append((tenant_id, limit))
        return [r for r in self._rows if r["tenant_id"] == tenant_id][:limit]


class _FakeReconStore:
    def __init__(self) -> None:
        self.runs: dict[str, dict[str, Any]] = {}

    def save_run(self, run: dict[str, Any]) -> None:
        # Simula ON CONFLICT (run_id) DO NOTHING
        if run["run_id"] not in self.runs:
            self.runs[run["run_id"]] = copy.deepcopy(run)


def test_worker_requires_tenant_id():
    with pytest.raises(ValueError, match="tenant_id"):
        ReconciliationWorker(
            tenant_id="   ",
            enterprise_store=_FakeEnterpriseStore([]),
            webhook_store=_FakeWebhookStore([]),
            recon_store=_FakeReconStore(),
        )


def test_worker_idempotent_tenant_isolated_and_read_only():
    requests = [
        {"id": "pr_a", "tenant_id": "tenant_a", "status": "VERIFIED", "amount": "10.00", "verified_tx_hash": "tx_a"},
        {"id": "pr_b", "tenant_id": "tenant_b", "status": "VERIFIED", "amount": "99.00", "verified_tx_hash": "tx_b"},
    ]
    snapshot = copy.deepcopy(requests)
    deliveries = [
        {"tenant_id": "tenant_a", "event_id": "evt_a", "status": "DELIVERED", "payload": {"tx_hash": "tx_a"}},
        {"tenant_id": "tenant_b", "event_id": "evt_b", "status": "PENDING", "payload": {"tx_hash": "tx_b"}},
    ]

    ent_store = _FakeEnterpriseStore(requests)
    wh_store = _FakeWebhookStore(deliveries)
    recon_store = _FakeReconStore()

    worker = ReconciliationWorker(
        tenant_id="tenant_a",
        enterprise_store=ent_store,
        webhook_store=wh_store,
        recon_store=recon_store,
        batch_size=50,
    )

    r1 = worker.run_once(run_id="run_fixed_1")
    r2 = worker.run_once(run_id="run_fixed_1")
    assert r1.run_id == r2.run_id == "run_fixed_1"
    assert len(recon_store.runs) == 1
    assert recon_store.runs["run_fixed_1"]["tenant_id"] == "tenant_a"
    assert r1.checked_requests == 1
    assert r1.checked_payments == 1
    assert len(r1.discrepancies) == 0
    assert ent_store.calls == [("tenant_a", 50), ("tenant_a", 50)]
    assert wh_store.calls == [("tenant_a", 50), ("tenant_a", 50)]
    # Solo lectura: nunca muta pagos existentes
    assert requests == snapshot


def test_worker_detects_discrepancy_and_stops_cleanly():
    requests = [
        {"id": "pr_a", "tenant_id": "tenant_a", "status": "VERIFIED", "amount": "10.00", "verified_tx_hash": "tx_a"},
    ]
    ent_store = _FakeEnterpriseStore(requests)
    wh_store = _FakeWebhookStore([])  # Sin notificación entregada
    recon_store = _FakeReconStore()

    worker = ReconciliationWorker(
        tenant_id="tenant_a",
        enterprise_store=ent_store,
        webhook_store=wh_store,
        recon_store=recon_store,
        detected_payments_loader=lambda _t, _lim: [{"tx_hash": "tx_unassoc", "request_id": None}],
        internal_records_loader=lambda _t, _lim: [],
        poll_seconds=0.05,
    )
    run = worker.run_once(run_id="run_disc_1")
    types = {d.type for d in run.discrepancies}
    assert "UNVERIFIED_DETECTED" in types
    assert "UNASSOCIATED_PAYMENT" in types
    assert "MISSING_INTERNAL_RECORD" in types
    assert recon_store.runs["run_disc_1"]["tenant_id"] == "tenant_a"

    # Apagado limpio con stop_event
    worker.stop_event.set()
    worker.run_forever()
