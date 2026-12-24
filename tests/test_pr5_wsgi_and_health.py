"""Pruebas PR 5: entrypoint WSGI, /healthz y /readyz sin filtrar secretos."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any

from wsgi import build_wsgi_app


class _FakeCursor:
    def __init__(self, *, mig_count: int = 4, fail: bool = False) -> None:
        self._mig_count = mig_count
        self._fail = fail
        self._row: dict[str, Any] | None = None

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def execute(self, sql: str, params: tuple[Any, ...] = ()):
        if self._fail:
            raise RuntimeError("SECRET_DSN_PASSWORD_LEAK")
        if "SELECT 1" in sql:
            self._row = {"ok": 1}
        elif "schema_migrations" in sql:
            self._row = {"cnt": self._mig_count}

    def fetchone(self):
        return self._row


class _FakeConn:
    def __init__(self, *, mig_count: int = 4, fail: bool = False) -> None:
        self._mig_count = mig_count
        self._fail = fail

    def cursor(self):
        return _FakeCursor(mig_count=self._mig_count, fail=self._fail)

    def commit(self):
        return None

    def rollback(self):
        return None


class _FakePool:
    def __init__(self, *, mig_count: int = 4, fail: bool = False) -> None:
        self._mig_count = mig_count
        self._fail = fail

    @contextmanager
    def connection(self):
        yield _FakeConn(mig_count=self._mig_count, fail=self._fail)


def test_healthz_is_pure_liveness_without_db():
    # Incluso con DB caída, /healthz debe responder 200
    app, _ = build_wsgi_app(
        env="development",
        pool=_FakePool(fail=True),
        register_atexit=False,
    )
    resp = app.test_client().get("/healthz")
    assert resp.status_code == 200
    assert resp.get_json() == {"status": "ok"}


def test_readyz_reports_ok_incomplete_and_unavailable_without_secrets(monkeypatch):
    monkeypatch.delenv("RIELX_DEV_DATABASE_URL", raising=False)
    monkeypatch.setenv("RIELX_ENCRYPTION_KEY_B64", "SUPER_SECRET_KEY_VALUE")

    # DB OK + migraciones completas -> 200
    app_ok, _ = build_wsgi_app(
        env="sandbox",
        pool=_FakePool(mig_count=4),
        register_atexit=False,
    )
    r_ok = app_ok.test_client().get("/readyz")
    assert r_ok.status_code == 200
    body_ok = r_ok.get_json()
    assert body_ok["status"] == "ready"
    assert body_ok["checks"]["database"] == "ok"
    assert body_ok["checks"]["crypto"] == "configured"
    assert "SUPER_SECRET_KEY_VALUE" not in r_ok.get_data(as_text=True)

    # Migraciones incompletas -> 503
    app_mig, _ = build_wsgi_app(
        env="development",
        pool=_FakePool(mig_count=2),
        register_atexit=False,
    )
    r_mig = app_mig.test_client().get("/readyz")
    assert r_mig.status_code == 503
    assert r_mig.get_json()["checks"]["database"] == "migrations_incomplete"

    # DB caída -> 503 sin filtrar str(exc) ni secretos
    app_down, _ = build_wsgi_app(
        env="development",
        pool=_FakePool(fail=True),
        register_atexit=False,
    )
    r_down = app_down.test_client().get("/readyz")
    assert r_down.status_code == 503
    assert r_down.get_json()["checks"]["database"] == "db_unavailable"
    assert "SECRET_DSN_PASSWORD_LEAK" not in r_down.get_data(as_text=True)
