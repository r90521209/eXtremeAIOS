"""XAIOS-189 (D51): configuration validation requires an ``erp_check`` on every ``skip_when`` clause."""

from __future__ import annotations

from pathlib import Path

from aios.common.config import validate


def test_skip_when_clause_without_erp_check_is_an_error(repo_copy: Path) -> None:
    process = repo_copy / "config" / "processes" / "p2p" / "process.yaml"
    text = process.read_text(encoding="utf-8")
    marker = "          erp_check: {read: get_document, args: {doc_type: purchase_order, doc_id: {fact: case.po.id}}, field: document.amount_twd}\n"
    assert marker in text
    process.write_text(text.replace(marker, ""), encoding="utf-8", newline="")
    errors = validate(repo_copy, None).errors
    assert any("has no erp_check" in e and "case.po.amount_twd" in e for e in errors), errors
