"""The NOT_IMPLEMENTED error code of the fail-closed gateway actions (XAIOS-65, third acceptance criterion).

The stub actions of the other criteria were replaced by real ones (XAIOS-248), so their tests are gone.
"""

from __future__ import annotations

from pathlib import Path

import yaml
from aios.common.config import validate
from aios.common.errors import ERROR_CODES

REPO = Path(__file__).resolve().parents[2]


def test_ac3_error_code_is_in_contract_and_registry_and_config_validates():
    contract = yaml.safe_load((REPO / "contracts/gateway.tools.yaml").read_text(encoding="utf-8"))
    tools = contract.get("tools", contract)
    assert "NOT_IMPLEMENTED" in tools["simulate_action"]["errors"]
    assert "NOT_IMPLEMENTED" in ERROR_CODES
    assert validate(REPO, None).errors == []
