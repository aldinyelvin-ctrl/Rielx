"""Pruebas de validación estructural de openapi_v1.json."""

import json
from pathlib import Path


def test_openapi_v1_structure_and_contracts():
    spec_path = Path("openapi_v1.json")
    assert spec_path.is_file()

    spec = json.loads(spec_path.read_text(encoding="utf-8"))
    assert spec["openapi"] == "3.1.0"

    paths = spec["paths"]
    assert "/v1/payment-requests" in paths
    assert "/v1/webhook-endpoints" in paths
    assert "/v1/reconciliation/runs" in paths
    assert "/v1/reports" in paths

    post_pr = paths["/v1/payment-requests"]["post"]
    header_names = {p["name"] for p in post_pr["parameters"] if p["in"] == "header"}
    assert "Idempotency-Key" in header_names

    expected_codes = {"200", "201", "400", "401", "403", "404", "409", "422", "429", "500", "503"}
    assert expected_codes.issubset(set(post_pr["responses"].keys()))

    err_schema = spec["components"]["schemas"]["ErrorResponse"]
    assert err_schema["required"] == ["success", "error"]
    assert "request_id" in err_schema["properties"]["error"]["required"]
