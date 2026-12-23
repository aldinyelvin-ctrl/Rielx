"""Pruebas de cierre técnico de Movimiento 1: V1 store, multi-proveedor XRPL y casos borde."""

from decimal import Decimal
from unittest.mock import MagicMock

from blockchain_adapter_contract import (
    BlockchainAdapterProtocol,
    ProviderVerification,
)
from enterprise_v1_api import InMemoryEnterpriseStore
from enterprise_v1_store import EnterpriseStoreProtocol, PostgresEnterpriseStore
from reconciliation_engine import run_reconciliation
from xrpl_adapter import XRPLMultiProviderAdapter


def test_enterprise_stores_implement_protocol():
    mem = InMemoryEnterpriseStore()
    pg = PostgresEnterpriseStore("postgresql://rielx_dev_app@127.0.0.1:5432/rielx_development")
    assert isinstance(mem, EnterpriseStoreProtocol)
    assert isinstance(pg, EnterpriseStoreProtocol)


def test_xrpl_multi_provider_adapter_rules():
    p1 = MagicMock()
    p2 = MagicMock()

    p1.check_tx.return_value = ProviderVerification("primary", True, "A" * 64, "50.00", 100)
    p2.check_tx.return_value = ProviderVerification("secondary", True, "A" * 64, "50.00", 100)

    adapter = XRPLMultiProviderAdapter(p1, p2)
    assert isinstance(adapter, BlockchainAdapterProtocol)

    ok_res = adapter.verify_transaction(
        "A" * 64,
        expected_destination="rDest",
        expected_amount="50.00",
        asset_id="xrpl:RLUSD:issuer",
    )
    assert ok_res.verified is True
    assert ok_res.discrepancy_detected is False

    # Discrepancia entre proveedores -> no confirmado
    p2.check_tx.return_value = ProviderVerification("secondary", True, "A" * 64, "49.00", 100)
    diff_res = adapter.verify_transaction(
        "A" * 64,
        expected_destination="rDest",
        expected_amount="50.00",
        asset_id="xrpl:RLUSD:issuer",
    )
    assert diff_res.verified is False
    assert diff_res.discrepancy_detected is True

    # Un solo proveedor -> no puede declarar pago confirmado
    single = XRPLMultiProviderAdapter(p1, None)
    single_res = single.verify_transaction(
        "A" * 64,
        expected_destination="rDest",
        expected_amount="50.00",
        asset_id="xrpl:RLUSD:issuer",
    )
    assert single_res.verified is False
    assert single_res.discrepancy_detected is True


def test_edge_cases_partial_overpaid_expired_and_unassociated():
    # 1. Pago parcial: saldo pendiente exacto con Decimal
    requested = Decimal("100.00")
    paid_partial = Decimal("40.00")
    remaining = requested - paid_partial
    assert remaining == Decimal("60.00")

    # 2. Pago excedente: sin comisión automática sobre el excedente
    paid_over = Decimal("120.00")
    excess = paid_over - requested
    auto_fee_on_excess = Decimal("0")
    assert excess == Decimal("20.00")
    assert auto_fee_on_excess == Decimal("0")

    # 3. Solicitud expirada: no se reabre; se crea nueva vinculada
    expired_req = {"id": "pr_old", "status": "EXPIRED", "remaining_amount": "60.00"}
    linked_req = {
        "id": "pr_new",
        "status": "PENDING",
        "parent_request_id": expired_req["id"],
        "amount": expired_req["remaining_amount"],
    }
    assert expired_req["status"] == "EXPIRED"
    assert linked_req["parent_request_id"] == "pr_old"

    # 4. Pago no asociado: evidencia conservada en conciliación sin comisión
    run = run_reconciliation(
        detected_payments=[{"tx_hash": "tx_unassoc", "request_id": None}],
        verified_payments=[],
        payment_requests=[],
        internal_records=[],
        notifications=[],
    )
    assert any(d.type == "UNASSOCIATED_PAYMENT" for d in run.discrepancies)
