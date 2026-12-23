"""Pruebas P0-5: autenticación de usuarios humanos y sesiones opacas en /panel/api/*."""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from dev_server import create_dev_app
from panel_auth import (
    PUBLIC_LOGIN_ERROR,
    SESSION_COOKIE_NAME,
    InMemoryPanelAuthStore,
    hash_password,
    hash_session_token,
    verify_password,
)


def _future_iso() -> str:
    return (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()


def _setup_app(*, env: str = "development"):
    now_ref = [datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)]
    auth_store = InMemoryPanelAuthStore(clock_utc=lambda: now_ref[0])
    auth_store.create_user(
        tenant_id="tenant_a",
        email="owner@a.local",
        password="CorrectPasswordA!",
        role="OWNER",
    )
    auth_store.create_user(
        tenant_id="tenant_a",
        email="finance@a.local",
        password="CorrectPasswordFin!",
        role="FINANCE",
    )
    auth_store.create_user(
        tenant_id="tenant_a",
        email="viewer@a.local",
        password="CorrectPasswordView!",
        role="VIEWER",
    )
    auth_store.create_user(
        tenant_id="tenant_a",
        email="disabled@a.local",
        password="CorrectPasswordDis!",
        role="OWNER",
        status="DISABLED",
    )
    auth_store.create_user(
        tenant_id="tenant_b",
        email="owner@b.local",
        password="CorrectPasswordB!",
        role="OWNER",
    )
    app = create_dev_app(env=env, panel_auth_store=auth_store)
    return app, auth_store, now_ref


def _login(client, email: str, password: str):
    resp = client.post(
        "/panel/api/auth/login",
        json={"email": email, "password": password},
    )
    return resp


def test_password_hashing_and_session_token_sha256():
    pw_hash = hash_password("StrongPass123!")
    assert pw_hash.startswith("scrypt$16384$8$1$")
    assert verify_password("StrongPass123!", pw_hash) is True
    assert verify_password("WrongPass!", pw_hash) is False
    assert verify_password("StrongPass123!", "invalid_format") is False

    store = InMemoryPanelAuthStore()
    u = store.create_user(
        tenant_id="t1",
        email="u@t1.local",
        password="pw",
        role="OWNER",
    )
    raw_token, _, _ = store.create_session(user_id=u["id"], tenant_id="t1")
    # Nunca almacenar el token en claro en el store
    assert raw_token not in store.sessions
    assert hash_session_token(raw_token) in store.sessions


def test_login_generic_401_without_user_enumeration():
    app, _, _ = _setup_app()
    client = app.test_client()

    r_missing = _login(client, "nobody@a.local", "x")
    r_wrong = _login(client, "owner@a.local", "wrong")
    r_disabled = _login(client, "disabled@a.local", "CorrectPasswordDis!")

    for resp in (r_missing, r_wrong, r_disabled):
        assert resp.status_code == 401
        assert resp.get_json()["error"]["message"] == PUBLIC_LOGIN_ERROR


def test_session_cookie_flags_in_sandbox():
    app, _, _ = _setup_app(env="sandbox")
    client = app.test_client()

    resp = _login(client, "owner@a.local", "CorrectPasswordA!")
    assert resp.status_code == 200
    set_cookie = resp.headers.get("Set-Cookie", "")
    assert f"{SESSION_COOKIE_NAME}=" in set_cookie
    assert "HttpOnly" in set_cookie
    assert "SameSite=Lax" in set_cookie
    assert "Secure" in set_cookie


def test_panel_endpoints_reject_unauthenticated_expired_and_revoked_sessions():
    app, _, now_ref = _setup_app()
    client = app.test_client()

    for path in (
        "/panel/api/auth/me",
        "/panel/api/payment-requests",
        "/panel/api/webhook-endpoints",
        "/panel/api/webhook-deliveries",
        "/panel/api/reconciliation/runs",
        "/panel/api/reconciliation/discrepancies",
        "/panel/api/reports",
    ):
        assert client.get(path).status_code == 401

    # Ruta /panel/api/* inexistente devuelve 404 JSON
    r_404 = client.get("/panel/api/does-not-exist")
    assert r_404.status_code == 404
    assert r_404.get_json()["error"]["code"] == "NOT_FOUND"

    # Login -> /me ok
    r_login = _login(client, "owner@a.local", "CorrectPasswordA!")
    assert r_login.status_code == 200
    csrf = r_login.get_json()["csrf_token"]
    assert client.get("/panel/api/auth/me").status_code == 200

    # Expirar sesión
    now_ref[0] = now_ref[0] + timedelta(hours=9)
    assert client.get("/panel/api/auth/me").status_code == 401

    # Nuevo login -> logout revoca sesión
    now_ref[0] = datetime(2026, 12, 23, 12, 0, 0, tzinfo=timezone.utc)
    r_login2 = _login(client, "owner@a.local", "CorrectPasswordA!")
    raw_cookie = r_login2.headers["Set-Cookie"].split(";")[0].split("=", 1)[1]
    csrf2 = r_login2.get_json()["csrf_token"]

    r_logout = client.post(
        "/panel/api/auth/logout",
        headers={"X-CSRF-Token": csrf2},
    )
    assert r_logout.status_code == 200

    # Reusar la cookie revocada debe devolver 401
    client.set_cookie(SESSION_COOKIE_NAME, raw_cookie)
    assert client.get("/panel/api/auth/me").status_code == 401


def test_csrf_and_role_enforcement_on_panel_mutations():
    app, _, _ = _setup_app()
    client = app.test_client()

    r_login = _login(client, "owner@a.local", "CorrectPasswordA!")
    csrf = r_login.get_json()["csrf_token"]

    pr_payload = {
        "network": "STELLAR",
        "asset": "XLM",
        "amount": "10.00",
        "internal_reference": "INV-CSRF",
        "expires_at": _future_iso(),
    }

    # Sin CSRF -> 403
    assert (
        client.post(
            "/panel/api/payment-requests",
            json=pr_payload,
            headers={"Idempotency-Key": "idem-p1"},
        ).status_code
        == 403
    )

    # CSRF inválido -> 403
    assert (
        client.post(
            "/panel/api/payment-requests",
            json=pr_payload,
            headers={"Idempotency-Key": "idem-p1", "X-CSRF-Token": "bad_csrf"},
        ).status_code
        == 403
    )

    # Con CSRF válido -> 201
    assert (
        client.post(
            "/panel/api/payment-requests",
            json=pr_payload,
            headers={"Idempotency-Key": "idem-p1", "X-CSRF-Token": csrf},
        ).status_code
        == 201
    )

    # VIEWER rechazado en POST
    c_view = app.test_client()
    csrf_v = _login(c_view, "viewer@a.local", "CorrectPasswordView!").get_json()["csrf_token"]
    assert (
        c_view.post(
            "/panel/api/payment-requests",
            json=pr_payload,
            headers={"Idempotency-Key": "idem-v1", "X-CSRF-Token": csrf_v},
        ).status_code
        == 403
    )
    assert (
        c_view.post(
            "/panel/api/webhook-endpoints",
            json={"url": "https://a.example/hook"},
            headers={"X-CSRF-Token": csrf_v},
        ).status_code
        == 403
    )

    # FINANCE rechazado en POST /panel/api/webhook-endpoints
    c_fin = app.test_client()
    csrf_f = _login(c_fin, "finance@a.local", "CorrectPasswordFin!").get_json()["csrf_token"]
    assert (
        c_fin.post(
            "/panel/api/webhook-endpoints",
            json={"url": "https://a.example/hook"},
            headers={"X-CSRF-Token": csrf_f},
        ).status_code
        == 403
    )


def test_panel_multi_tenant_isolation_and_v1_rejects_panel_cookie():
    app, _, _ = _setup_app()
    c_a = app.test_client()
    c_b = app.test_client()

    csrf_a = _login(c_a, "owner@a.local", "CorrectPasswordA!").get_json()["csrf_token"]
    csrf_b = _login(c_b, "owner@b.local", "CorrectPasswordB!").get_json()["csrf_token"]

    assert (
        c_a.post(
            "/panel/api/payment-requests",
            json={
                "network": "STELLAR",
                "asset": "XLM",
                "amount": "11.00",
                "internal_reference": "REF-A",
                "end_to_end_id": "E2E-PANEL-A",
                "expires_at": _future_iso(),
            },
            headers={"Idempotency-Key": "idem-pa", "X-CSRF-Token": csrf_a},
        ).status_code
        == 201
    )
    assert (
        c_b.post(
            "/panel/api/payment-requests",
            json={
                "network": "STELLAR",
                "asset": "XLM",
                "amount": "22.00",
                "internal_reference": "REF-B",
                "end_to_end_id": "E2E-PANEL-B",
                "expires_at": _future_iso(),
            },
            headers={"Idempotency-Key": "idem-pb", "X-CSRF-Token": csrf_b},
        ).status_code
        == 201
    )

    # Aislamiento en GET
    list_a = c_a.get("/panel/api/payment-requests").get_json()["data"]
    list_b = c_b.get("/panel/api/payment-requests").get_json()["data"]
    assert [x["end_to_end_id"] for x in list_a] == ["E2E-PANEL-A"]
    assert [x["end_to_end_id"] for x in list_b] == ["E2E-PANEL-B"]

    # Cross-tenant verify -> 404 indistinguible de inexistente
    r_cross = c_a.post(
        "/panel/api/payment-requests/E2E-PANEL-B/verify",
        json={"tx_hash": "tx_x"},
        headers={"X-CSRF-Token": csrf_a},
    )
    r_missing = c_a.post(
        "/panel/api/payment-requests/E2E-MISSING/verify",
        json={"tx_hash": "tx_x"},
        headers={"X-CSRF-Token": csrf_a},
    )
    assert r_cross.status_code == 404
    assert r_missing.status_code == 404
    assert r_cross.get_json()["error"]["code"] == r_missing.get_json()["error"]["code"] == "NOT_FOUND"

    # /v1/* NO acepta cookie de panel (sigue exigiendo HMAC v2)
    assert c_a.get("/v1/payment-requests").status_code == 401
    assert c_a.get("/v1/webhook-endpoints").status_code == 401


@pytest.mark.skipif(
    not os.environ.get("RIELX_DEV_DATABASE_URL"),
    reason="RIELX_DEV_DATABASE_URL no configurado en esta sesión",
)
def test_live_postgres_migration_006_idempotent_and_panel_auth_flow():
    from db_pool import create_connection_pool
    from panel_auth import PostgresPanelAuthStore
    from tenant_auth_store import PostgresTenantAuthStore

    dsn = os.environ["RIELX_DEV_DATABASE_URL"]
    mig_sql = (
        Path(__file__).resolve().parent.parent
        / "migrations"
        / "006_panel_users_and_sessions.sql"
    ).read_text(encoding="utf-8")

    pool = create_connection_pool(dsn, min_size=1, max_size=4)
    try:
        # Ejecutar migración 006 dos veces (idempotencia)
        with pool.connection() as conn:
            conn.execute(mig_sql)
            conn.execute(mig_sql)
            conn.commit()

        tenant_id = f"t_p05_{uuid.uuid4().hex[:8]}"
        email = f"owner_{uuid.uuid4().hex[:8]}@p05.local"
        t_store = PostgresTenantAuthStore(pool=pool, env="development")
        t_store.create_tenant(tenant_id=tenant_id, name="P05 Live", environment="development")

        p_store = PostgresPanelAuthStore(pool=pool, env="development")
        p_store.create_user(
            tenant_id=tenant_id,
            email=email,
            password="LivePassword123!",
            role="OWNER",
        )

        app = create_dev_app(env="development", pool=pool, panel_auth_store=p_store)
        client = app.test_client()

        r_login = _login(client, email, "LivePassword123!")
        assert r_login.status_code == 200
        csrf = r_login.get_json()["csrf_token"]

        e2e = f"E2E-{tenant_id}"
        r_create = client.post(
            "/panel/api/payment-requests",
            json={
                "network": "STELLAR",
                "asset": "XLM",
                "amount": "12.0000000",
                "internal_reference": f"INV-{e2e}",
                "end_to_end_id": e2e,
                "expires_at": _future_iso(),
            },
            headers={"Idempotency-Key": f"idem-{e2e}", "X-CSRF-Token": csrf},
        )
        assert r_create.status_code == 201

        r_list = client.get("/panel/api/payment-requests")
        assert r_list.status_code == 200
        assert [x["end_to_end_id"] for x in r_list.get_json()["data"]] == [e2e]

        assert (
            client.post(
                "/panel/api/auth/logout",
                headers={"X-CSRF-Token": csrf},
            ).status_code
            == 200
        )
        assert client.get("/panel/api/auth/me").status_code == 401
    finally:
        pool.close()
