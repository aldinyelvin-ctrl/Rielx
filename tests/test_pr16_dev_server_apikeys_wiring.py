from __future__ import annotations

import logging
import time
import pytest

from dev_server import _make_auth_lookup, create_dev_app
from enterprise_auth import ApiKeyRecord, compute_hmac_signature


class _RecordAuthStore:
    def __init__(self, record: ApiKeyRecord | None) -> None:
        self._record = record
        self.called_record_with: list[str] = []
        self.called_legacy = False

    def get_active_api_key_record(self, key_id: str) -> ApiKeyRecord | None:
        self.called_record_with.append(key_id)
        if self._record is not None and self._record.key_id == key_id:
            return self._record
        return None

    def get_active_api_key(self, key_id: str) -> dict | None:
        self.called_legacy = True
        raise AssertionError("No debe usar get_active_api_key cuando existe get_active_api_key_record")


class _LegacyAuthStore:
    def __init__(self, row: dict | None) -> None:
        self._row = row
        self.called_with: list[str] = []

    def get_active_api_key(self, key_id: str) -> dict | None:
        self.called_with.append(key_id)
        if self._row is not None and self._row["key_id"] == key_id:
            return self._row
        return None


def test_make_auth_lookup_prefers_get_active_api_key_record_without_decryptor(caplog) -> None:
    secret_value = "super_secret_hmac_value_for_test_only"
    record = ApiKeyRecord(
        key_id="k_record_1",
        secret=secret_value,
        role="DEVELOPER",
        tenant_id="tenant_a",
    )
    store = _RecordAuthStore(record)
    lookup = _make_auth_lookup(store, secret_decryptor=None)

    with caplog.at_level(logging.DEBUG):
        resolved = lookup("k_record_1")
        missing = lookup("k_unknown")

    assert resolved == record
    assert missing is None
    assert store.called_record_with == ["k_record_1", "k_unknown"]
    assert store.called_legacy is False
    assert secret_value not in caplog.text


def test_make_auth_lookup_legacy_fallback_with_secret_decryptor() -> None:
    store = _LegacyAuthStore(
        {
            "key_id": "k_legacy_1",
            "secret_ciphertext": "enc:abc",
            "role": "VIEWER",
            "tenant_id": "tenant_legacy",
        }
    )
    with pytest.raises(ValueError, match="secret_decryptor requerido"):
        _make_auth_lookup(store, secret_decryptor=None)

    decryptor_calls: list[str] = []

    def _decrypt(value: str) -> str:
        decryptor_calls.append(value)
        return "decrypted_legacy_secret"

    lookup = _make_auth_lookup(store, secret_decryptor=_decrypt)
    resolved = lookup("k_legacy_1")

    assert resolved is not None
    assert resolved.key_id == "k_legacy_1"
    assert resolved.secret == "decrypted_legacy_secret"
    assert resolved.role == "VIEWER"
    assert resolved.tenant_id == "tenant_legacy"
    assert store.called_with == ["k_legacy_1"]
    assert decryptor_calls == ["enc:abc"]


def test_dev_app_uses_record_auth_store_end_to_end_without_leaking_secret() -> None:
    secret_value = "hmac_end_to_end_secret_pr16"
    record = ApiKeyRecord(
        key_id="k_e2e_pr16",
        secret=secret_value,
        role="VIEWER",
        tenant_id="tenant_pr16",
    )
    store = _RecordAuthStore(record)
    app = create_dev_app(env="development", auth_store=store, secret_decryptor=None)
    client = app.test_client()

    ts = str(int(time.time()))
    nonce = "nonce-pr16-1"
    sig = compute_hmac_signature(
        secret=secret_value,
        method="GET",
        path="/v1/payment-requests",
        timestamp=ts,
        body=b"",
        query_string="",
        nonce=nonce,
    )
    ok_resp = client.get(
        "/v1/payment-requests",
        headers={
            "X-Rielx-Key": "k_e2e_pr16",
            "X-Rielx-Timestamp": ts,
            "X-Rielx-Nonce": nonce,
            "X-Rielx-Signature": sig,
        },
    )
    assert ok_resp.status_code == 200
    assert store.called_record_with == ["k_e2e_pr16"]
    assert store.called_legacy is False
    assert secret_value not in ok_resp.get_data(as_text=True)

    bad_resp = client.get(
        "/v1/payment-requests",
        headers={
            "X-Rielx-Key": "k_e2e_pr16",
            "X-Rielx-Timestamp": ts,
            "X-Rielx-Nonce": "nonce-pr16-2",
            "X-Rielx-Signature": "0" * 64,
        },
    )
    assert bad_resp.status_code == 401
    assert secret_value not in bad_resp.get_data(as_text=True)
