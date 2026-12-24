from __future__ import annotations

import time
from unittest.mock import patch

from dev_server import create_dev_app
from enterprise_auth import ApiKeyRecord, compute_hmac_signature


class _FakePool:
    pass


def test_create_dev_app_auto_instantiates_postgres_tenant_auth_store_with_pool() -> None:
    fake_pool = _FakePool()
    fake_ring = object()
    secret_value = "autostore_hmac_secret_pr17"
    created: list[dict] = []

    class _StubTenantAuthStore:
        def __init__(self, *, pool=None, env="development", keyring=None, **_kwargs) -> None:
            created.append({"pool": pool, "env": env, "keyring": keyring})

        def get_active_api_key_record(self, key_id: str) -> ApiKeyRecord | None:
            if key_id == "k_auto_1":
                return ApiKeyRecord(
                    key_id="k_auto_1",
                    secret=secret_value,
                    role="VIEWER",
                    tenant_id="tenant_auto",
                )
            return None

    with (
        patch("dev_server.PostgresTenantAuthStore", _StubTenantAuthStore),
        patch("dev_server.PostgresEnterpriseStore") as mock_ent_cls,
        patch("dev_server.PostgresWebhookStore"),
        patch("dev_server.PostgresReconciliationStore"),
        patch("dev_server.PostgresReportStore"),
        patch("dev_server.PostgresAuditStore"),
        patch("dev_server.PostgresPanelAuthStore"),
        patch("dev_server.PostgresReplayCache") as mock_replay_cls,
    ):
        mock_ent_cls.return_value.list_payment_requests.return_value = []
        mock_replay_cls.return_value.check_and_store.return_value = True
        app = create_dev_app(env="development", pool=fake_pool, key_ring=fake_ring)
        client = app.test_client()

        ts = str(int(time.time()))
        nonce = "nonce-pr17-auto"
        sig = compute_hmac_signature(
            secret=secret_value,
            method="GET",
            path="/v1/payment-requests",
            timestamp=ts,
            body=b"",
            query_string="",
            nonce=nonce,
        )
        resp = client.get(
            "/v1/payment-requests",
            headers={
                "X-Rielx-Key": "k_auto_1",
                "X-Rielx-Timestamp": ts,
                "X-Rielx-Nonce": nonce,
                "X-Rielx-Signature": sig,
            },
        )

    assert len(created) == 1
    assert created[0]["pool"] is fake_pool
    assert created[0]["env"] == "development"
    assert created[0]["keyring"] is fake_ring
    assert resp.status_code == 200
    assert secret_value not in resp.get_data(as_text=True)


def test_create_dev_app_does_not_auto_instantiate_when_key_lookup_provided() -> None:
    fake_pool = _FakePool()
    with (
        patch("dev_server.PostgresTenantAuthStore") as mock_auth_cls,
        patch("dev_server.PostgresEnterpriseStore"),
        patch("dev_server.PostgresWebhookStore"),
        patch("dev_server.PostgresReconciliationStore"),
        patch("dev_server.PostgresReportStore"),
        patch("dev_server.PostgresAuditStore"),
        patch("dev_server.PostgresPanelAuthStore"),
        patch("dev_server.PostgresReplayCache"),
    ):
        create_dev_app(env="development", pool=fake_pool, key_lookup=lambda _k: None)

    mock_auth_cls.assert_not_called()
