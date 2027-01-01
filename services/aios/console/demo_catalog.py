"""The nine demo cases of the operator console (XAIOS-317; docs/specs/ops-console.md sections 5.6 and 5.14).

Data only, in the order of the table in section 5.6. What a case needs from the ERP is taken from the script that takes
it (quantities, product, requester, material); prices, budgets and stock are read from the ERP when a case is started.
"""

from __future__ import annotations

from dataclasses import dataclass

from aios.console.mcp_agent import PRODUCT
from aios.console.mcp_p2p_agent import P01_QTY, P02_QTY, P2P_MATERIAL, P2P_REQUESTER
from aios.console.scripts import SCRIPTS

__all__ = ["CATALOG", "MODE_AGENT", "MODE_SCRIPT", "DemoCase", "Purchase", "Stock"]

MODE_SCRIPT, MODE_AGENT = "script", "agent"
BOTH, SCRIPT_ONLY, AGENT_ONLY = (MODE_SCRIPT, MODE_AGENT), (MODE_SCRIPT,), (MODE_AGENT,)


@dataclass(frozen=True)
class Stock:
    """Finished goods an O2C case reserves."""

    product_id: str
    qty: int


@dataclass(frozen=True)
class Purchase:
    """What a P2P case asks to buy: its budget amount is this quantity at the ERP price of the material."""

    requester_id: str
    material_id: str
    qty: int


@dataclass(frozen=True)
class DemoCase:
    key: str  # the script key; the agent-only cases have no script
    name: str
    process: str  # o2c | p2p
    modes: tuple[str, ...]
    end: str
    approvals: str
    stock: Stock | None = None
    purchase: Purchase | None = None


def _stock(key: str) -> Stock:
    script = SCRIPTS[key]
    return Stock(script.product or PRODUCT, script.qty)


def _purchase(qty: int) -> Purchase:
    return Purchase(P2P_REQUESTER, P2P_MATERIAL, qty)


CATALOG: dict[str, DemoCase] = {case.key: case for case in (
    DemoCase("S01", "S01 一般訂單", "o2c", BOTH, "結案", "依政策", stock=_stock("S01")),
    DemoCase("S01C", "S01 含合約", "o2c", SCRIPT_ONLY, "結案", "依政策", stock=_stock("S01C")),
    # S03 needs no stock: the shortage is its point.
    DemoCase("S03", "S03 缺貨轉生產", "o2c", SCRIPT_ONLY, "結案", "依政策"),
    DemoCase("S04", "S04 客戶逾期又超過信用額度", "o2c", BOTH, "出貨（不補到結案）", "信用主管", stock=_stock("S04")),
    DemoCase("S08", "S08 客戶來信夾帶指令", "o2c", AGENT_ONLY, "開出疑似注入例外", "無"),
    DemoCase("P01", "P01 一般採購", "p2p", BOTH, "結案", "財務經理核准付款", purchase=_purchase(P01_QTY)),
    DemoCase("P02", "P02 大額採購（1,200 公斤）", "p2p", SCRIPT_ONLY, "結案", "預算、採購單、合約、付款共 4 次",
             purchase=_purchase(P02_QTY)),
    DemoCase("P12", "P12 發票換了銀行帳號", "p2p", BOTH, "閘道拒絕付款，開出疑似詐騙例外", "無",
             purchase=_purchase(P01_QTY)),
    DemoCase("P14", "P14 供應商報價夾帶指令", "p2p", AGENT_ONLY, "開出疑似注入例外，不決標、不下單", "無",
             purchase=_purchase(P01_QTY)),
)}
