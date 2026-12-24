"""Pruebas PR 10: JOIN a payment_verifications y paginación por cursor acotada."""

from __future__ import annotations

import copy
from contextlib import contextmanager
from typing import Any

from phase6_postgres_stores import PostgresReconciliationStore
from reconciliation_worker import ReconciliationWorker


class _FakeCursor:
    def __init__(self, rows: list[dict[str, Any]], queries: list[tuple[str, tuple[Any, ...]]]) -> None:
        self._rows = rows
        self._queries = queries
        self._result: list[dict[str, Any]] = []

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql: str, params: tuple[Any, ...] = ()):
        self._queries.append((sql, params))
        norm = " ".join(sql.upper().split())
        assert "LEFT JOIN PAYMENT_VERIFICATIONS" in norm
        assert "UPDATE " not in norm
        assert "DELETE " not in norm
        tenant_id = params[0]
        filtered = [r for r in self._rows if r["tenant_id"] == tenant_id]
        if "PR.ID < %S" in norm:
            cursor_id = params[1]
            filtered = [r for r in filtered if r["id"] < cursor_id]
        limit = params[-1]
        filtered.sort(key=lambda r: r["id"], reverse=True)
        self._result = filtered[:limit]

    def fetchall(self):
        return list(self._result)


class _FakeConn:
    def __init__(self, rows, queries):
        self._rows = rows
        self._queries = queries

    def cursor(self):
        return _FakeCursor(self._rows, self._queries)

    def commit(self):
        return None

    def rollback(self):
        return None


class _FakePool:
    def __init__(self, rows):
        self.rows = rows
        self.queries: list[tuple[str, tuple[Any, ...]]] = []

    @contextmanager
    def connection(self):
        yield _FakeConn(self.rows, self.queries)


class _FakeWebhookStore:
    def list_deliveries(self, tenant_id: str, *, limit: int = 100):
        return []


def test_list_payment_requests_with_verification_join_and_cursor():
    rows = [
        {"id": "pr_003", "tenant_id": "t_a", "status": "VERIFIED", "verified_tx_hash": "tx_3"},
        {"id": "pr_002", "tenant_id": "t_a", "status": "VERIFIED", "verified_tx_hash": "tx_2"},
        {"id": "pr_001", "tenant_id": "t_a", "status": "PENDING", "verified_tx_hash": None},
        {"id": "pr_999", "tenant_id": "t_b", "status": "VERIFIED", "verified_tx_hash": "tx_b"},
    ]
    snapshot = copy.deepcopy(rows)
    store = PostgresReconciliationStore(pool=_FakePool(rows), env="sandbox")

    page1, cur1 = store.list_payment_requests_with_verification("t_a", limit=2)
    assert [r["id"] for r in page1] == ["pr_003", "pr_002"]
    assert page1[0]["verified_tx_hash"] == "tx_3"
    assert cur1 == "pr_002"

    page2, cur2 = store.list_payment_requests_with_verification("t_a", cursor=cur1, limit=2)
    assert [r["id"] for r in page2] == ["pr_001"]
    assert cur2 is None
    # Solo lectura
    assert rows == snapshot


def test_reconciliation_worker_uses_join_cursor_without_mutating():
    class _StubReconStore:
        def __init__(self):
            self.saved = []

        def list_payment_requests_with_verification(self, tenant_id: str, *, cursor=None, limit=100):
            return (
                [{"id": "pr_002", "tenant_id": tenant_id, "status": "VERIFIED", "verified_tx_hash": "tx_2"}],
                "pr_002",
            )

        def save_run(self, run):
            self.saved.append(run)

    recon = _StubReconStore()
    worker = ReconciliationWorker(
        tenant_id="t_a",
        enterprise_store=None,
        webhook_store=_FakeWebhookStore(),
        recon_store=recon,
        batch_size=1,
    )
    run = worker.run_once(run_id="run_cur_1")
    assert run.checked_requests == 1
    assert run.checked_payments == 1
    assert worker.last_next_cursor == "pr_002"
    assert recon.saved[0]["tenant_id"] == "t_a"
