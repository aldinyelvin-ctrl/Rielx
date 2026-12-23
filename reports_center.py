"""Centro de Reportes único y configurable para Rielx."""

from __future__ import annotations

import csv
import io
import json
from decimal import Decimal
from typing import Any, Literal, Sequence

ReportFormat = Literal["JSON", "CSV", "TXT", "PDF"]

REPORT_CATEGORIES: frozenset[str] = frozenset(
    {
        "PAYMENTS_RECEIVED",
        "PAYMENTS_VERIFIED",
        "PARTIAL_PAYMENTS",
        "OVERPAID_PAYMENTS",
        "LATE_PAYMENTS",
        "FEES",
        "PENDING_REQUESTS",
        "EXPIRED_REQUESTS",
        "CANCELLED_REQUESTS",
        "UNASSOCIATED_PAYMENTS",
        "DISCREPANCIES",
        "RECONCILIATIONS",
        "NOTIFICATIONS",
    }
)


def _reject_floats(value: Any) -> None:
    if isinstance(value, float):
        raise ValueError("No se permiten valores float en reportes; use Decimal o string")
    if isinstance(value, dict):
        for v in value.values():
            _reject_floats(v)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _reject_floats(item)


def _json_default(obj: Any) -> Any:
    if isinstance(obj, Decimal):
        return str(obj)
    raise TypeError(f"Tipo no serializable: {type(obj).__name__}")


def build_report(
    *,
    category: str,
    records: Sequence[dict[str, Any]],
    period_start: str,
    period_end: str,
) -> dict[str, Any]:
    if category not in REPORT_CATEGORIES:
        raise ValueError(f"Categoría de reporte no soportada: {category}")
    _reject_floats(records)
    return {
        "category": category,
        "period_start": period_start,
        "period_end": period_end,
        "total_records": len(records),
        "records": list(records),
    }


def export_report(report: dict[str, Any], fmt: ReportFormat) -> bytes:
    _reject_floats(report)
    norm_fmt = fmt.upper()
    records: list[dict[str, Any]] = report.get("records", [])

    if norm_fmt == "JSON":
        return json.dumps(report, default=_json_default, indent=2).encode("utf-8")

    if norm_fmt == "CSV":
        buf = io.StringIO()
        if records:
            fieldnames = list(records[0].keys())
            writer = csv.DictWriter(buf, fieldnames=fieldnames)
            writer.writeheader()
            for row in records:
                writer.writerow(
                    {k: (str(v) if isinstance(v, Decimal) else v) for k, v in row.items()}
                )
        return buf.getvalue().encode("utf-8")

    if norm_fmt == "TXT":
        lines = [
            f"RIELX REPORT: {report['category']}",
            f"PERIOD: {report['period_start']} .. {report['period_end']}",
            f"TOTAL: {report['total_records']}",
        ]
        for row in records:
            lines.append(json.dumps(row, default=_json_default))
        return "\n".join(lines).encode("utf-8")

    if norm_fmt == "PDF":
        # Base estructurada minimalista PDF-1.4 sin dependencias externas pesadas.
        summary = f"Rielx {report['category']} ({report['total_records']} records)"
        pdf_text = (
            "%PDF-1.4\n"
            "1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n"
            "2 0 obj << /Type /Pages /Kids [] /Count 0 >> endobj\n"
            f"% {summary}\n"
            "%%EOF\n"
        )
        return pdf_text.encode("utf-8")

    raise ValueError(f"Formato de exportación no soportado: {fmt}")
