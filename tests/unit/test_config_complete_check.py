"""XAIOS-286 (D70): configuration validation of a step's ``complete_check``."""

from __future__ import annotations

from pathlib import Path

import yaml
from aios.common.config import validate

OWN = "{read: get_document, args: {doc_type: contract, doc_id: {fact: case.contract.id}}, field: document.case_id, equals_case_id: true}"
BAD = {
    "unknown read": OWN.replace("get_document", "no_such_tool"),
    "arg not of the tool": OWN.replace("doc_type: contract", "nope: contract"),
    "fact not in schema": OWN.replace("case.contract.id", "case.contract.nothing"),
    "neither expected value": OWN.replace(", equals_case_id: true", ""),
    "both expected values": OWN.replace("equals_case_id: true", "equals_case_id: true, equals: signed"),
}


def test_complete_check_errors_are_reported_and_the_repository_config_is_clean(repo_copy: Path) -> None:
    assert validate(repo_copy, None).errors == []
    for pid in ("o2c", "p2p"):
        steps = yaml.safe_load((repo_copy / "config" / "processes" / pid / "process.yaml").read_text(encoding="utf-8"))["steps"]
        assert next(s for s in steps if s["id"] == "contract")["complete_check"]
    process = repo_copy / "config" / "processes" / "o2c" / "process.yaml"
    text = process.read_text(encoding="utf-8")
    assert OWN in text
    for name, bad in BAD.items():
        process.write_text(text.replace(OWN, bad, 1), encoding="utf-8", newline="")
        errors = validate(repo_copy, None).errors
        assert any("complete_check" in e and "(D70)" in e for e in errors), (name, errors)
