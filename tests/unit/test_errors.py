"""aios.common.errors: error codes equal the contracts' union; the error envelope."""

import json
import shutil
from pathlib import Path

import pytest
import yaml
from aios.common import errors

REPO_ROOT = Path(__file__).resolve().parents[2]
CONTRACTS_DIR = REPO_ROOT / "contracts"


def _union_from_contracts(contracts_dir):
    """Independent reading of the contracts (does not reuse errors.contract_error_codes)."""
    codes, retryable = set(), set()
    for path in sorted(contracts_dir.glob("*.tools.yaml")):
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        for tool in data["tools"].values():
            codes.update(tool.get("errors") or [])
        retryable.update((data.get("error_handling") or {}).get("retryable") or [])
    return codes | retryable, retryable


def test_contracts_dir_points_at_repo():
    assert errors.CONTRACTS_DIR.resolve() == CONTRACTS_DIR.resolve()


def test_error_codes_equal_contract_union():
    codes, _ = _union_from_contracts(CONTRACTS_DIR)
    assert set(errors.ERROR_CODES) == codes
    assert len(errors.ERROR_CODES) == 27


def test_retryable_equals_contract_union():
    _, retryable = _union_from_contracts(CONTRACTS_DIR)
    assert set(errors.RETRYABLE) == retryable
    assert errors.RETRYABLE == {"ERP_UNAVAILABLE", "TRACKER_UNAVAILABLE", "TIMEOUT"}
    assert errors.RETRYABLE <= errors.ERROR_CODES


def test_compare_with_contracts_is_clean():
    assert errors.compare_with_contracts() == []
    assert errors.contract_error_codes() == (errors.ERROR_CODES, errors.RETRYABLE)


def _copy_contracts(tmp_path):
    target = tmp_path / "contracts"
    target.mkdir()
    for path in CONTRACTS_DIR.glob("*.tools.yaml"):
        shutil.copy(path, target / path.name)
    return target


def _edit(path, change):
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    change(data)
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")


def test_new_code_in_contract_is_reported(tmp_path):
    contracts = _copy_contracts(tmp_path)
    _edit(contracts / "tracker.tools.yaml", lambda d: d["tools"]["get_case"].setdefault("errors", []).append("BRAND_NEW"))
    problems = errors.compare_with_contracts(contracts)
    assert problems == ["BRAND_NEW: declared in contracts but missing from ERROR_CODES"]


def test_new_retryable_code_in_contract_is_reported(tmp_path):
    contracts = _copy_contracts(tmp_path)
    _edit(contracts / "gateway.tools.yaml", lambda d: d["error_handling"]["retryable"].append("CONFLICT"))
    problems = errors.compare_with_contracts(contracts)
    assert problems == ["CONFLICT: retryable in contracts but missing from RETRYABLE"]


def test_extra_code_in_module_is_reported(tmp_path):
    contracts = _copy_contracts(tmp_path)
    problems = errors.compare_with_contracts(
        contracts,
        codes=errors.ERROR_CODES | {"ONLY_IN_CODE"},
        retryable=errors.RETRYABLE | {"UNKNOWN_STEP"},
    )
    assert problems == [
        "ONLY_IN_CODE: in ERROR_CODES but not declared in any contract",
        "UNKNOWN_STEP: in RETRYABLE but not retryable in any contract",
    ]


def test_comments_are_not_read(tmp_path):
    contracts = _copy_contracts(tmp_path)
    path = contracts / "erp.tools.yaml"
    path.write_text(
        path.read_text(encoding="utf-8") + "\n# errors: [COMMENT_ONLY]\n", encoding="utf-8"
    )
    assert errors.compare_with_contracts(contracts) == []


# --- envelope -----------------------------------------------------------------------------


def test_error_envelope_shape():
    message = "版本已過期。請重新呼叫 get_case。"
    envelope = errors.error_envelope("CONFLICT", message)
    assert envelope == {"error": {"code": "CONFLICT", "message": message, "retryable": False}}
    assert set(envelope) == {"error"}
    assert set(envelope["error"]) == {"code", "message", "retryable"}
    assert json.loads(json.dumps(envelope, ensure_ascii=False)) == envelope


@pytest.mark.parametrize("code", sorted(errors.ERROR_CODES))
def test_retryable_follows_code(code):
    assert errors.error_envelope(code, "m")["error"]["retryable"] is (code in errors.RETRYABLE)


def test_timeout_is_retryable():
    assert errors.error_envelope("TIMEOUT", "請稍後重試。")["error"]["retryable"] is True


def test_caller_cannot_pass_retryable():
    with pytest.raises(TypeError):
        errors.error_envelope("CONFLICT", "m", retryable=True)
    with pytest.raises(TypeError):
        errors.ToolError("CONFLICT", "m", retryable=True)


@pytest.mark.parametrize("code", ["NOPE", "conflict", "", None, "NOT_A_CODE"])
def test_unknown_code_rejected(code):
    with pytest.raises(ValueError):
        errors.error_envelope(code, "m")
    with pytest.raises(ValueError):
        errors.ToolError(code, "m")


@pytest.mark.parametrize("message", ["", "   ", "\n\t", None])
def test_blank_message_rejected(message):
    with pytest.raises(ValueError):
        errors.error_envelope("CONFLICT", message)
    with pytest.raises(ValueError):
        errors.ToolError("CONFLICT", message)


def test_tool_error_envelope_matches():
    message = "版本已過期。請重新呼叫 get_case。"
    error = errors.ToolError("CONFLICT", message)
    assert error.to_envelope() == errors.error_envelope("CONFLICT", message)
    assert error.code == "CONFLICT"
    assert error.message == message
    assert error.retryable is False
    assert isinstance(error, Exception)
    assert str(error) == f"CONFLICT: {message}"
