"""Pruebas estructurales del MVP Panel Empresarial."""

from pathlib import Path


def test_panel_empresarial_mvp_files_and_contracts():
    html_path = Path("panel_empresarial/index.html")
    css_path = Path("panel_empresarial/styles.css")
    js_path = Path("panel_empresarial/app.js")

    assert html_path.is_file()
    assert css_path.is_file()
    assert js_path.is_file()

    html = html_path.read_text(encoding="utf-8")
    assert 'lang="es"' in html
    assert "no custodial" in html.lower()
    assert "Mainnet" in html
    assert "POST /v1/payment-requests" in html
    assert "XRPL (ACTIVE)" in html
    assert "STELLAR (ACTIVE - Testnet)" in html
    assert "SOLANA (ACTIVE - Devnet)" in html
    assert "ETHEREUM (ACTIVE - Sepolia)" in html
    assert "OPEN | UNDER_REVIEW | RESOLVED | REJECTED" in html
    for fmt in ("JSON", "CSV", "TXT", "PDF"):
        assert fmt in html
