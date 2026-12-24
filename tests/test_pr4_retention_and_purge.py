"""Pruebas PR 4: purga por lotes acotados de ReplayCache y retención de idempotency_keys (12 meses)."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any

from retention_worker import RetentionWorker


class _FakeReplayCache:
    def __init__(self, counts: list[int]) -> None:
        self._counts = list(counts)
        self.calls: list[tuple[int | None, int]] = []

    def purge_expired(self, *, now_seconds: int | None = None, limit: int = 1000) -> int:
        self.calls.append((now_seconds, limit))
        return self._counts.pop(0) if self._counts else 0


class _FakeCursor:
    def __init__(self, state: dict[str, Any]) -> None:
        self._state = state
        self.rowcount = 0
        self._row: dict[str, Any] | None = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql: str, params: tuple[Any, ...] = ()):
        self._state["sqls"].append((sql, params))
        norm = " ".join(sql.upper().split())
        # Garantía de no tocar nunca evidencia financiera ni audit_events
        for forbidden in (
            "PAYMENT_REQUESTS",
            "PAYMENT_VERIFICATIONS",
            "AUDIT_EVENTS",
            "OUTBOX_EVENTS",
            "RECONCILIATION_",
        ):
            assert forbidden not in norm

        if "SELECT COUNT(*)" in norm and "IDEMPOTENCY_KEYS" in norm:
            now_dt = params[0]
            expired = sum(1 for exp in self._state["idem_retain_until"] if exp <= now_dt)
            self._row = {"expired_count": expired}
        elif "DELETE FROM IDEMPOTENCY_KEYS" in norm:
            now_dt, limit = params
            keep = []
            deleted = 0
            for exp in self._state["idem_retain_until"]:
                if exp <= now_dt and deleted < limit:
                    deleted += 1
                else:
                    keep.append(exp)
            self._state["idem_retain_until"] = keep
            self.rowcount = deleted

    def fetchone(self):
        return self._row


class _FakeConn:
    def __init__(self, state: dict[str, Any]) -> None:
        self._state = state

    def cursor(self):
        return _FakeCursor(self._state)

    def commit(self):
        self._state["commits"] += 1


class _FakePool:
    def __init__(self, retain_dates: list[Any]) -> None:
        self.state: dict[str, Any] = {
            "idem_retain_until": list(retain_dates),
            "sqls": [],
            "commits": 0,
        }

    @contextmanager
    def connection(self):
        yield _FakeConn(self.state)


def test_retention_worker_bounded_replay_batches_and_dry_run():
    from datetime import datetime, timedelta, timezone

    now_ts = 1_800_000_000
    now_dt = datetime.fromtimestamp(now_ts, tz=timezone.utc)
    # 1 fila expirada (>12 meses) y 1 fila vigente (dentro de 12 meses)
    pool = _FakePool([now_dt - timedelta(days=1), now_dt + timedelta(days=180)])
    cache = _FakeReplayCache([100, 37])

    worker = RetentionWorker(
        replay_cache=cache,
        pool=pool,
        batch_size=100,
        max_batches=5,
        dry_run_idempotency=True,
    )
    summary = worker.run_once(now_seconds=now_ts)
    assert summary["replay_cache_purged"] == 137
    assert cache.calls == [(now_ts, 100), (now_ts, 100)]
    assert summary["idempotency_keys"] == {"dry_run": True, "affected": 1}
    # En dry_run no elimina ninguna fila
    assert len(pool.state["idem_retain_until"]) == 2


def test_retention_worker_purges_only_expired_idempotency_keys():
    from datetime import datetime, timedelta, timezone

    now_ts = 1_800_000_000
    now_dt = datetime.fromtimestamp(now_ts, tz=timezone.utc)
    vigente = now_dt + timedelta(days=90)
    pool = _FakePool(
        [
            now_dt - timedelta(days=2),
            now_dt - timedelta(seconds=1),
            vigente,
        ]
    )
    cache = _FakeReplayCache([0])

    worker = RetentionWorker(
        replay_cache=cache,
        pool=pool,
        batch_size=1,
        max_batches=2,
        dry_run_idempotency=False,
    )
    summary = worker.run_once(now_seconds=now_ts)
    assert summary["idempotency_keys"] == {"dry_run": False, "affected": 2}
    # Solo queda la fila vigente dentro de la ventana de 12 meses
    assert pool.state["idem_retain_until"] == [vigente]
    assert pool.state["commits"] == 1
