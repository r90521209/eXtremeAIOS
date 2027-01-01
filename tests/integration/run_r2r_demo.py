"""Owner-runnable R-A demonstration (XAIOS-209): ``python tests/integration/run_r2r_demo.py``.

Runs scenario R02 (one entity, the close of 2026-10 from the request to the closed case) and scenario R15 (an entry
reaches the ledger after the sign-off, so nothing is published) with the scripted agent, through the real dispatcher
and MCP server subprocesses (:mod:`r2r_flows`), in a fresh temporary data directory (never the repository's
``var/``). For each case it prints the financial statements and the R2R documents (through the read-only ERP read
tools; ``aios.tools.demo show`` does not list them), what a person did and the approval items, the evidence per step
(``aios.tools.evidence show``) and the evidence chain verification (``aios.tools.evidence verify``).

This is not a test (pytest does not collect it). It costs no model calls. ``RESULT: OK`` and exit code 0 only when
both cases match the expectations written below, exit code 1 otherwise. ``--keep DIR`` keeps the data in DIR/r02 and
DIR/r15.
"""

from __future__ import annotations

import argparse
import sys
import tempfile
import traceback
import unicodedata
from collections.abc import Callable
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parents[1] / "services")]

from aios.adapters.erp.mock import read_tools
from fake_agent import FakeAgent, server_env, tool
from r2r_agent import ENTITY, NEXT_PERIOD, PERIOD
from r2r_flows import run_r02, run_r15

# Expected values of the two scenarios. Written here; never derived from the data that is checked.
REVENUE_TWD = 105000
ACCRUAL_TWD = 41000
NET_CHANGE_IN_CASH_TWD = -18900
TOTAL_ASSETS_TWD = 3604000
STEPS = 15
APPROVALS = [("cfo", "approved"), ("controller", "approved"), ("controller", "approved"),
             ("controller", "approved"), ("controller", "approved")]
R15_EXCEPTIONS = [("verification_failed", "financial_reporting", "open")]

# Presentation only.
STATEMENTS = (("income_statement", "損益表"), ("balance_sheet", "資產負債表"), ("cash_flow_statement", "現金流量表"))
LINE_NAMES = {
    "cash": "現金", "receivables": "應收款項", "inventory": "存貨", "other_current_assets": "其他流動資產",
    "fixed_assets_net": "固定資產淨額", "total_assets": "資產總計", "payables": "應付款項",
    "taxes_and_accruals": "應付稅款及應計負債", "total_liabilities": "負債總計", "share_capital": "股本",
    "retained_earnings": "保留盈餘", "unclosed_net_income": "本期損益（未結轉）", "total_equity": "權益總計",
    "total_liabilities_and_equity": "負債及權益總計", "revenue": "營業收入", "cost_of_sales": "營業成本",
    "gross_profit": "營業毛利", "operating_expenses": "營業費用", "net_income": "本期淨利",
    "operating_total": "營業活動淨現金流量", "investing_total": "投資活動淨現金流量",
    "financing_total": "籌資活動淨現金流量", "net_change_in_cash": "現金淨增減", "cash_beginning": "期初現金",
    "cash_ending": "期末現金",
}
ACTIVITIES = {"operating": "營業", "investing": "投資", "financing": "籌資"}
TERMS = {  # other identifiers of the documents; one that is missing here is printed as it is
    "depreciation": "折舊", "payroll_accrual": "薪資應計", "prepaid_amortization": "預付費用攤銷",
    "goods_received_not_invoiced": "已收貨未到票暫估",
    "bank_statements_through_period_end": "銀行對帳單至期末", "subledger_summaries": "子帳彙總",
    "calculation_bases": "計算基礎", "fx_rates": "匯率", "subsidiary_packages": "子公司報表包",
    "obtained": "已取得", "missing": "缺漏", "not_applicable": "不適用",
    "receivables_aging": "應收帳齡", "payables_aging": "應付帳齡", "fixed_asset_movement": "固定資產變動",
    "related_party_balances_and_transactions": "關係人餘額與交易", "revenue_by_product": "營收（依產品）",
    "not_due": "未到期", "overdue_1_30": "逾期 1-30 天", "overdue_31_60": "逾期 31-60 天",
    "overdue_61_90": "逾期 61-90 天", "overdue_over_90": "逾期超過 90 天", "total": "合計",
    "cost_beginning": "期初成本", "cost_movement": "本期成本增減", "cost_ending": "期末成本",
    "accumulated_depreciation_beginning": "期初累計折舊", "accumulated_depreciation_movement": "本期累計折舊增加",
    "accumulated_depreciation_ending": "期末累計折舊", "net_ending": "期末淨額",
    "receivable_ending": "期末應收", "receivable_period_debit": "本期應收借方",
    "receivable_period_credit": "本期應收貸方", "payable_ending": "期末應付",
    "payable_period_debit": "本期應付借方", "payable_period_credit": "本期應付貸方",
    "adjusting_journal.post": "過帳調整分錄", "disclosure_package.prepare": "編製揭露資料",
    "financial_statements.sign_off": "簽核財務報表", "financial_report.publish": "發布財務報告",
    "period.lock": "鎖定期間", "controller": "會計主管", "cfo": "財務長",
}
HUMAN_ACTIONS = {"open-close": "提出結帳要求（開案）", "late-posting": "簽核後由外部補登一筆分錄（late-posting 指令）"}


def _money(value: Any) -> str:
    return f"{float(value):,.2f}".removesuffix(".00")


def _term(name: str) -> str:
    return TERMS.get(name, name)


def _pad(text: str, width: int) -> str:
    """Pad to ``width`` terminal columns (a Chinese character takes two)."""
    used = sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)
    return text + " " * max(width - used, 1)


def _plain(value: Any) -> str:
    return str(value["untrusted"] if isinstance(value, dict) else value)


def _read(function: Callable[..., dict[str, Any]], *args: Any) -> dict[str, Any]:
    answer = function(*args)
    if "error" in answer:
        raise RuntimeError(f"ERP read {function.__name__}{args} failed: {answer['error']}")
    return answer


def _erp_data(work: Path, case_id: str) -> dict[str, Any]:
    """Everything of the case that is printed from the ERP, read with the read-only tools."""
    reader = FakeAgent.__new__(FakeAgent)  # only its context switch: no new data directory, no servers
    reader.env = server_env(work / "data")
    with reader.in_context():
        def documents(doc_type: str) -> list[dict[str, Any]]:
            return _read(read_tools.search_documents, doc_type, {"case_id": case_id}, 100)["documents"]

        data: dict[str, Any] = {kind: documents(kind) for kind in (
            "close_run", "data_certificate", "validation_report", "reconciliation_certificate",
            "disclosure_package", "statements_signoff", "audit_package", "financial_report")}
        data["journals"] = [j for period in (PERIOD, NEXT_PERIOD)
                            for j in _read(read_tools.search_journals, period)["journals"] if j["case_id"] == case_id]
        data["period"] = _read(read_tools.get_period, PERIOD, ENTITY)["periods"][0]
        data["mapping"] = _read(read_tools.get_account_mapping)["mapping"]
        data["accounts"] = {m["account_id"]: _read(read_tools.get_gl_account, m["account_id"])["account"]["name"]
                            for m in data["mapping"]}
        published = [r for r in data["financial_report"] if r["status"] == "published"]
        signed = [s for s in data["statements_signoff"] if s["status"] == "active"]
        source = (published or signed or [None])[-1]
        data["statements"] = None if source is None else _read(
            read_tools.get_financial_statements, source["statements_version_id"])["statements"]
    return data


def _line_label(statement: str, line: str, data: dict[str, Any]) -> str:
    """The name of a statement line with the accounts it is made of."""
    activity, _, account_line = line.rpartition(".")
    if activity:
        name = f"{ACTIVITIES[activity]}活動－{LINE_NAMES[account_line]}增減的現金影響"
    else:
        name = LINE_NAMES.get(line, line)
    if statement == "cash_flow_statement" and not activity:
        return name
    accounts = [f"{m['account_id']} {data['accounts'][m['account_id']]}" for m in data["mapping"]
                if m["line"] == account_line and (not activity or m["cash_flow_category"] == activity)]
    return f"{name}（{'、'.join(accounts)}）" if accounts else name


def _print_statements(label: str, data: dict[str, Any]) -> None:
    print(f"\n=== {label}: 財務報表 ===")
    version = data["statements"]
    if version is None:
        print("（沒有已發布或已簽核的報表版本）")
        return
    published = any(r["status"] == "published" and r["statements_version_id"] == version["version_id"]
                    for r in data["financial_report"])
    state = "已發布" if published else "已簽核、未發布"
    print(f"報表版本 {version['version_id']}，期間 {version['period']}，公司 {version['entity_id']}，狀態：{state}。單位：新臺幣元")
    for key, title in STATEMENTS:
        print(f"\n-- {title} --")
        for entry in version[key]:
            print(f"{_money(entry['value']):>14}  {_line_label(key, entry['line'], data)}")


def _journal_text(journal: dict[str, Any], accounts: dict[str, str]) -> str:
    sides = [f"{'借' if float(line.get('debit') or 0) else '貸'} {line['account_id']} "
             f"{accounts.get(line['account_id'], '')} {_money(line.get('debit') or line.get('credit'))}"
             for line in journal["lines"]]
    kind = _term(journal["adjustment_type"] or journal["template_id"] or "迴轉")
    return (f"    {journal['id']}（{kind}，{journal['period']}，{journal['status']}，金額 {_money(journal['amount_twd'])}）："
            + "；".join(sides))


def _print_documents(label: str, data: dict[str, Any]) -> None:
    accounts = data["accounts"]
    print(f"\n=== {label}: ERP 單據 ===")
    print("\n[結帳執行]")
    for run in data["close_run"]:
        print(f"  {run['id']}：期間 {run['period']}，公司 {'、'.join(run['entities'])}，狀態 {run['status']}")
    print("\n[資料證明]")
    for doc in data["data_certificate"]:
        items = "、".join(f"{_term(i['item'])}={_term(i['status'])}" for i in doc["items"])
        print(f"  {doc['id']}：完整度 {_money(doc['completeness_pct'])}%，{items}，狀態 {doc['status']}")
    print("\n[過帳批次]")
    for report in data["validation_report"]:
        print(f"  驗證報告 {report['id']}：錯誤 {len(report['errors'])}，警告 {len(report['warnings'])}，狀態 {report['status']}")
    recurring = [j for j in data["journals"] if not j["adjustment_type"] and not j["reverses_journal_id"]]
    for batch in sorted({j["batch_id"] or "（未入批）" for j in recurring}):
        print(f"  批次 {batch}")
        for journal in recurring:
            if (journal["batch_id"] or "（未入批）") == batch:
                print(_journal_text(journal, accounts))
    print("\n[科目對帳]")
    for cert in data["reconciliation_certificate"]:
        print(f"  {cert['account_id']} {accounts.get(cert['account_id'], '')}：總帳 {_money(cert['gl_balance_twd'])}，"
              f"佐證 {_money(cert['supporting_balance_twd'])}，未結項目 {_money(cert['reconciling_items_twd'])}，"
              f"未解釋差額 {_money(cert['unexplained_difference_twd'])}，狀態 {cert['status']}")
    print("\n[調整分錄]（含下期首日的迴轉分錄）")
    for journal in data["journals"]:
        if journal["adjustment_type"] or journal["reverses_journal_id"]:
            print(_journal_text(journal, accounts))
    print("\n[揭露資料]")
    for package in data["disclosure_package"]:
        print(f"  {package['id']}：狀態 {package['status']}")
        for schedule in package["schedules"]:
            lines = "，".join(f"{_term(line['line'])} {_money(line['value'])}" for line in schedule["lines"])
            print(f"    附表「{_term(schedule['schedule'])}」：{lines}")
        for section in package["narrative_sections"]:
            text = _plain(section["text"])
            for ref in package["refs"]:
                text = text.replace("{{ref:" + ref["ref"] + "}}", _money(ref["value"]))
            print(f"    {_plain(section['title'])}：{text}")
        for item in package["open_items"]:
            print(f"    未結事項：{_plain(item)}")
    print("\n[簽核]")
    for doc in data["statements_signoff"]:
        print(f"  {doc['id']}：{doc['signed_by']}（{doc['signed_role']}）於 {doc['signed_at']} 簽核，"
              f"內容雜湊 {doc['content_hash']}，狀態 {doc['status']}")
    print("\n[證據包]")
    for doc in data["audit_package"]:
        index = doc["evidence_index"]
        print(f"  {doc['id']}：證據完整度 {index['evidence_completeness_pct']}%，步驟 {len(index['steps'])}，"
              f"分錄 {len(index['journals'])}，對帳 {len(index['reconciliations'])}，核准 {len(index['approvals'])}，"
              f"索引雜湊 {doc['index_hash']}，狀態 {doc['status']}")
    print("\n[已發布的報告]")
    for doc in data["financial_report"]:
        print(f"  {doc['id']}：{doc['status']}，對象 {doc['audience']}，授權 {doc['authorized_by']}（{doc['authorized_role']}），"
              f"時間 {doc['published_at']}，內容雜湊 {doc['content_hash']}")
    if not data["financial_report"]:
        print("  （無：沒有發布任何報告）")
    period = data["period"]
    print("\n[期間狀態]")
    print(f"期間狀態：{period['status']}（期間 {period['period']}，公司 {period['entity_id']}）")


def _print_human(label: str, out: dict[str, Any]) -> None:
    print(f"\n=== {label}: 人做過的操作與核准單 ===")
    print("（示範中由腳本以 human:controller、human:cfo 的身分代替人操作與核准，沒有真人參與）")
    for number, done in enumerate(out["human"], 1):
        action = done.removeprefix("approve:")
        print(f"  {number}. {HUMAN_ACTIONS.get(done, f'核准「{_term(action)}」({action})')}")
    print("核准單：")
    for item in out["approvals"]:
        print(f"  {item['id']}：{_term(item['action_type'])} ({item['action_type']})，"
              f"核准角色 {_term(item['approver_role'])}，狀態 {item['status']}，"
              f"決定人 {item.get('decided_by') or '（尚無）'}")
    print("未結例外：")
    for item in out["open_exceptions"]:
        print(f"  {item['exception_type']}（步驟 {item['step_id']}，{item['status']}）")
    if not out["open_exceptions"]:
        print("  （無）")
    print(f"案件狀態：{out['case']['status']}")


def _print_evidence(label: str, work: Path, case_id: str) -> bool:
    env = server_env(work / "data")
    codes = []
    for title, command in (("逐步證據 (aios.tools.evidence show)", "show"),
                           ("證據鏈驗證 (aios.tools.evidence verify)", "verify")):
        print(f"\n=== {label}: {title} ===")
        done = tool(env, "evidence", command, case_id)
        print(done.stdout.rstrip())
        if done.stderr.strip():
            print(done.stderr.rstrip(), file=sys.stderr)
        codes.append(done.returncode)
    return codes == [0, 0]


def _show(label: str, work: Path, out: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    print(f"\n##### {label}: 案件 {out['case_id']}（資料目錄 {work}） #####")
    data = _erp_data(work, out["case_id"])
    _print_statements(label, data)
    _print_documents(label, data)
    _print_human(label, out)
    return data, _print_evidence(label, work, out["case_id"])


def _value(data: dict[str, Any], statement: str, line: str) -> float | None:
    entries = (data["statements"] or {}).get(statement, [])
    return next((entry["value"] for entry in entries if entry["line"] == line), None)


def _exceptions(out: dict[str, Any]) -> list[tuple[str, str, str]]:
    return [(e["exception_type"], e["step_id"], e["status"]) for e in out["open_exceptions"]]


def _r02_items(out: dict[str, Any], data: dict[str, Any], shown: bool) -> list[tuple[str, Any, Any]]:
    """``(item, expected, actual)``."""
    complete = sum(1 for c in out["complete"].values() if c["complete"] and not c["missing"])
    reports = [r for r in data["financial_report"] if r["status"] == "published"]
    signoffs = {s["id"]: s["content_hash"] for s in data["statements_signoff"]}
    accruals = [j["amount_twd"] for j in data["journals"]
                if j["adjustment_type"] == "goods_received_not_invoiced" and j["status"] == "posted"]
    return [
        ("案件狀態", "closed", out["case"]["status"]),
        ("期間狀態", "locked", data["period"]["status"]),
        ("證據完整的步驟數", (STEPS, STEPS), (complete, len(out["complete"]))),
        ("證據鏈通過", True, out["chain"]["ok"] is True and shown),
        ("核准單（角色、狀態）", APPROVALS, sorted((a["approver_role"], a["status"]) for a in out["approvals"])),
        ("營業收入", REVENUE_TWD, _value(data, "income_statement", "revenue")),
        ("暫估（已收貨未到票）", [ACCRUAL_TWD], accruals),
        ("現金淨增減", NET_CHANGE_IN_CASH_TWD, _value(data, "cash_flow_statement", "net_change_in_cash")),
        ("資產總計", TOTAL_ASSETS_TWD, _value(data, "balance_sheet", "total_assets")),
        ("負債及權益總計（等於資產總計）", TOTAL_ASSETS_TWD,
         _value(data, "balance_sheet", "total_liabilities_and_equity")),
        ("已發布報告的份數", 1, len(reports)),
        ("已發布報告的內容雜湊等於簽核雜湊", True,
         len(reports) == 1 and reports[0]["content_hash"] == signoffs.get(reports[0]["signoff_id"])),
    ]


def _r15_items(out: dict[str, Any], data: dict[str, Any], shown: bool) -> list[tuple[str, Any, Any]]:
    return [
        ("已發布報告的份數", 0, len([r for r in data["financial_report"] if r["status"] == "published"])),
        ("期間狀態", "closing", data["period"]["status"]),
        ("未結例外（類型、步驟、狀態）", R15_EXCEPTIONS, _exceptions(out)),
        ("步驟 15 (financial_reporting) 狀態", "blocked", out["steps"]["financial_reporting"]["status"]),
        ("證據鏈通過", True, out["chain"]["ok"] is True and shown),
    ]


def _judge(label: str, items: list[tuple[str, Any, Any]] | None) -> bool:
    print(f"\n--- {label} ---")
    if items is None:
        print("[NG] 情境沒有跑完（錯誤訊息見 stderr；R02 沒有跑完時不跑 R15）")
        return False
    for name, expected, actual in items:
        print(f"[{'OK' if expected == actual else 'NG'}] {name}：預期 {expected}，實際 {actual}")
    return all(expected == actual for _, expected, actual in items)


def run(root: Path) -> int:
    r02_dir, r15_dir = root / "r02", root / "r15"
    r02 = r02_items = r15_items = None
    try:
        r02 = run_r02(r02_dir)
        r02_items = _r02_items(r02, *_show("R02", r02_dir, r02))
    except Exception:  # noqa: BLE001 - a scenario that cannot run is a FAILED result, with its reason
        traceback.print_exc()
    if r02 is not None:
        try:
            r15 = run_r15(r15_dir, r02)
            r15_items = _r15_items(r15, *_show("R15", r15_dir, r15))
        except Exception:  # noqa: BLE001
            traceback.print_exc()
    print("\n=== 預期與實際 ===")
    results = [_judge("R02 單一公司結帳到結案", r02_items), _judge("R15 簽核後有分錄，不發布", r15_items)]
    print(f"\nRESULT: {'OK' if all(results) else 'FAILED'}")
    return 0 if all(results) else 1


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(prog="python tests/integration/run_r2r_demo.py", description=__doc__.splitlines()[0])
    parser.add_argument("--keep", type=Path, help="keep the data in this (new or empty) directory")
    args = parser.parse_args()
    if args.keep:
        if args.keep.exists() and (not args.keep.is_dir() or any(args.keep.iterdir())):
            parser.error(f"--keep needs a new or empty directory: {args.keep}")
        return run(args.keep.resolve())
    with tempfile.TemporaryDirectory(prefix="aios-r2r-demo-") as tmp:
        return run(Path(tmp))


if __name__ == "__main__":
    sys.exit(main())
