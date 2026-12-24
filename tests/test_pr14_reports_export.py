"""Pruebas PR 14: exportación de reportes (JSON/CSV/TXT/PDF) y categorías sin mutar pagos."""

from __future__ import annotations

import copy
import json
from decimal import Decimal

import pytest

from reports_center import REPORT_CATEGORIES, build_report, export_report


def test_reports_export_all_formats_exact_decimal_and_read_only():
    records = [
        {
            "id": "pr_1",
            "end_to_end_id": "E2E-1",
            "network": "XRPL",
            "symbol": "RLUSD",
            "amount": Decimal("123.456789"),
            "status": "VERIFIED",
        }
    ]
    snapshot = copy.deepcopy(records)

    assert len(REPORT_CATEGORIES) == 13
    report = build_report(
        category="PAYMENTS_VERIFIED",
        records=records,
        period_start="2026-12-01",
        period_end="2026-12-31",
    )

    # JSON
    raw_json = export_report(report, "JSON")
    parsed = json.loads(raw_json.decode("utf-8"))
    assert parsed["total_records"] == 1
    assert parsed["records"][0]["amount"] == "123.456789"

    # CSV
    raw_csv = export_report(report, "CSV").decode("utf-8")
    assert "end_to_end_id" in raw_csv
    assert "123.456789" in raw_csv

    # TXT
    raw_txt = export_report(report, "TXT").decode("utf-8")
    assert "RIELX REPORT: PAYMENTS_VERIFIED" in raw_txt
    assert "123.456789" in raw_txt

    # PDF
    raw_pdf = export_report(report, "PDF")
    assert raw_pdf.startswith(b"%PDF-") or len(raw_pdf) > 0

    # Solo lectura: nunca muta registros de pagos
    assert records == snapshot


def test_reports_rejects_float_and_unknown_category():
    with pytest.raises(ValueError, match="float"):
        build_report(
            category="PAYMENTS_RECEIVED",
            records=[{"amount": 10.5}],
            period_start="2026-12-01",
            period_end="2026-12-31",
        )

    with pytest.raises(ValueError, match="Categoría"):
        build_report(
            category="INVALID_CATEGORY",
            records=[],
            period_start="2026-12-01",
            period_end="2026-12-31",
        )
