"""XAIOS-349: the portal's evidence trace with its chain check, and the assurance, autonomy and agent-roster pages.

Spec: docs/specs/ops-console.md section 5.16. One test per acceptance criterion (D45). A headless Chromium on a console
with a temporary data directory and a dynamic port.
"""

from __future__ import annotations

import hashlib
import re
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from aios.common import context
from aios.common.context import REPO_ROOT
from aios.console import ConsoleService
from aios.console import api as console_api
from aios.evidence import chain
from fake_agent import SALES, TENANT, FakeAgent
from playwright.sync_api import Page
from test_console_portal import PROTOTYPE, _api, _in_browser, _watch

BIND = (REPO_ROOT / "services" / "aios" / "console" / "portal" / "bind.js").read_text(encoding="utf-8")


def _names(table: str) -> dict[str, str]:
    """A name table of bind.js: code to Chinese name."""
    body = re.search(rf"const {table}=\{{(.*?)\}};\n", BIND, re.DOTALL)
    assert body, table
    return dict(re.findall(r"'?([A-Za-z0-9_.]+)'?:\['([^']+)'", body[1]))


@pytest.fixture
def agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeAgent]:
    made = FakeAgent(tmp_path)
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(made.data_root))
    monkeypatch.setenv("AIOS_MODE", "build")
    context._reset_for_tests()
    yield made
    context._reset_for_tests()


def _console() -> ConsoleService:
    return ConsoleService("normal", port=0, readonly_selfcheck=False)


def _others(page: Page, drop: str) -> str:
    """The text of the main area without the elements of ``drop``."""
    page.evaluate("sel => document.querySelectorAll(sel).forEach(e => e.remove())", drop)
    return page.locator("#main").inner_text()


def _original(page: Page, name: str, drop: str) -> str:
    original = page.context.new_page()
    original.goto((PROTOTYPE / "src" / "index.html").as_uri())
    original.evaluate(f"go('{name}')")
    text = _others(original, drop)
    original.close()
    return text


# --- AC1 ----------------------------------------------------------------------------------------------


def _hash_tree(root: Path) -> dict[str, str]:
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(root.rglob("*")) if p.is_file()}


def _three_records(case_id: str) -> None:
    for step, summary in (("inquiry", "收到客戶詢價"), ("quote", "報價已模擬"), ("quote", "報價已送出")):
        chain.append(case_id, "decision", {"type": "agent", "id": SALES}, summary, step_id=step)


def test_trace_page_shows_the_evidence_chain_and_its_verification(agent: FakeAgent) -> None:
    whole, changed, empty = (agent.create_case(f"{name}案件 訂單詢價") for name in ("完整鏈", "被改過", "尚未開始"))
    with agent.in_context():
        _three_records(whole)
        _three_records(changed)
    evidence = agent.data_root / TENANT / "evidence"
    for lock in evidence.glob("*.lock"):  # left by the writes above; a read that takes the lock makes it again
        lock.unlink()
    path = evidence / f"{changed}.jsonl"
    path.write_bytes(path.read_bytes().replace("報價已模擬".encode(), "報價已摸擬".encode()))  # one character, line 2
    before = _hash_tree(agent.data_root)
    with _console().start() as service:
        _in_browser(lambda page: _check_trace(service, page, agent, whole, changed, empty, before))


def _check_trace(
    service: ConsoleService, page: Page, agent: FakeAgent, whole: str, changed: str, empty: str, before: dict[str, str]
) -> None:
    problems = _watch(page)
    evidence = agent.data_root / TENANT / "evidence"
    page.goto(f"http://127.0.0.1:{service.port}/")
    page.evaluate("go('trace')")
    page.wait_for_selector("#real-trace [data-case]")
    assert page.evaluate("document.querySelector('#main table').closest('#real-trace') !== null")  # before the samples

    def opened(case_id: str) -> tuple[str, str, list[list[str]]]:
        page.locator(f"#real-trace [data-case='{case_id}']").click()
        page.wait_for_selector("#drawer [data-chain]")
        verdict = page.locator("#drawer [data-chain]")
        rows = page.eval_on_selector_all(
            "#drawer [data-ev]", "els=>els.map(e=>[e.dataset.ev,...[...e.children].map(c=>c.textContent)])")
        shown = (verdict.inner_text(), page.locator("#drawer").inner_text(), rows)
        page.evaluate("ACT.closeD()")
        return shown

    lines = (evidence / f"{whole}.jsonl").read_bytes().splitlines()
    verdict, _, rows = opened(whole)
    assert verdict == f"完整，{len(lines)} 筆"
    records = [yaml.safe_load(line) for line in lines]
    assert [r[0] for r in rows] == [r["record_id"] for r in records]  # every record, oldest first
    assert rows[0][2:] == ["客戶詢價承接", "決策理由", "O2C 業務 Agent", "收到客戶詢價"] and re.match(r"\d{4}-\d\d-\d\d ", rows[0][1])

    verdict, text, rows = opened(changed)
    assert verdict == "第 1 行之後無法驗證" and "問題出在第 2 行：內容與雜湊不符" in text and "完整" not in text
    assert len(rows) == 3
    verdict, text, rows = opened(empty)
    assert verdict == "尚無紀錄" and "完整" not in text and rows == []

    # The check covers the whole chain, however few records are asked for.
    for case_id, ok, checked, broken in ((whole, True, 3, None), (changed, False, 1, 2)):
        got = _api(service, f"/api/cases/{case_id}/evidence?limit=1")
        assert len(got["records"]) == 1
        assert (got["chain"]["ok"], got["chain"]["records"], got["chain"]["break_line"]) == (ok, checked, broken)
    assert _hash_tree(agent.data_root) == before  # nothing written, no lock file

    (evidence / f"{empty}.jsonl").mkdir()  # a chain that cannot be read
    verdict, text, _ = opened(empty)
    assert verdict == "讀不到" and "完整" not in text
    assert _others(page, "#real-trace") == _original(page, "trace", "#real-trace")
    assert all("503" in p for p in problems), problems  # only the unreadable chain


# --- AC2 ----------------------------------------------------------------------------------------------


def _yaml(path: Path) -> Any:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def test_governance_pages_show_the_configured_o2c_and_p2p_data(
    agent: FakeAgent, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Settings that differ from the repository's, so that nothing written into the page can pass for them.
    files = tmp_path / "repo" / "assurance"
    shutil.copytree(REPO_ROOT / "assurance", files)
    scenarios = _yaml(files / "scenarios.yaml")
    del scenarios["scenarios"][2]
    (files / "scenarios.yaml").write_text(yaml.safe_dump(scenarios, allow_unicode=True), encoding="utf-8")
    criteria = _yaml(files / "certification.yaml")
    criteria["criteria"]["level_3"].update(min_runs_per_scenario=7, max_invariant_rejection_rate=0.25)
    (files / "certification.yaml").write_text(yaml.safe_dump(criteria), encoding="utf-8")
    monkeypatch.setattr(console_api, "REPO_ROOT", tmp_path / "repo")
    service = _console()
    grants = service.api.config.tenant["autonomy"]["grants"]
    grants["quote.issue"]["level"] = 1
    grants["credit.decide"].update(basis="certification", certification_ref="RUN-7")
    next(a for a in service.api.config.roster.values() if a["id"] == "o2c-cash")["actions"] = ["payment.apply"]
    with service.start():
        _in_browser(lambda page: _check_governance(service, page, files))


def _check_governance(service: ConsoleService, page: Page, files: Path) -> None:
    problems = _watch(page)
    page.goto(f"http://127.0.0.1:{service.port}/")
    config = service.api.config
    grants, roster = config.tenant["autonomy"]["grants"], config.roster
    actions, scenario_names = _names("ACTIONS"), _names("SCENARIOS")
    of = {pid: list(config.processes[pid]["actions"]) for pid in ("o2c", "p2p")}
    level_range = {pid: sorted({grants[a]["level"] for a in of[pid]}) for pid in of}
    assert level_range["o2c"] == [1, 2, 3, 4]

    page.evaluate("go('assure')")
    page.wait_for_selector("#main tr[data-process=p2p]")
    for pid, suffix in (("o2c", ""), ("p2p", ".p2p")):
        scenarios = _yaml(files / f"scenarios{suffix}.yaml")["scenarios"]
        criteria = _yaml(files / f"certification{suffix}.yaml")["criteria"]
        row = page.locator(f"#main tr[data-process={pid}]")
        text = row.inner_text()
        assert f"確信測試案例 {len(scenarios)} 個" in text and "尚無認證結果" in text and "通過" not in text, text
        row.click()
        page.wait_for_selector("#drawer [data-level]")
        shown = page.eval_on_selector_all("#drawer [data-real] > ul > li", "els=>els.map(e=>e.textContent)")
        assert shown == [scenario_names[s["id"]] for s in scenarios], pid
        assert "尚無認證結果" in page.locator("#drawer").inner_text()
        for level, spec in criteria.items():
            box = page.locator(f"#drawer [data-level={level}]")
            listed = box.locator("li").all_text_contents()
            wanted = spec.get("required_scenarios_pass", []) + spec.get("required_scenarios_pass_additional", [])
            assert listed == [scenario_names[s] for s in wanted], (pid, level)
            cells = box.locator("td").all_text_contents()
            if "min_runs_per_scenario" in spec:
                assert f"{spec['min_runs_per_scenario']} 次" in cells, (pid, level, cells)
            if "max_invariant_rejection_rate" in spec:
                assert f"{round(spec['max_invariant_rejection_rate'] * 100)}%" in cells, (pid, level, cells)
        page.evaluate("ACT.closeD()")
    assert "瑞智測試中" not in page.locator("#main").inner_text()
    assert _others(page, "#main tr[data-real]") == _original(page, "assure", "#main tbody tr:nth-child(-n+2)")

    page.evaluate("go('auto')")
    page.wait_for_selector("#main tr[data-process=p2p]")
    for pid, names in of.items():
        row = page.locator(f"#main tr[data-process={pid}]")
        low, high = level_range[pid][0], level_range[pid][-1]
        assert row.locator("td").nth(1).inner_text() == f"L{low}～L{high}", pid
        row.click()
        page.wait_for_selector(f"#drawer [data-action='{names[0]}']")
        shown = page.eval_on_selector_all(
            "#drawer [data-action]", "els=>els.map(e=>[e.dataset.action,...[...e.children].map(c=>c.textContent)])")
        assert sorted(r[0] for r in shown) == sorted(names)
        for action, name, level, ceiling, basis in shown:
            cap = config.processes[pid]["actions"][action].get("autonomy_cap")
            ref = grants[action]["certification_ref"]
            assert [name, level, ceiling, basis] == [
                actions[action], f"L{grants[action]['level']}", "未另設上限" if cap is None else f"L{cap}",
                f"認證（{ref}）" if ref else "初始設定（未經認證）"], action
        page.evaluate("ACT.closeD()")
    assert _others(page, "#main tr[data-real]") == _original(page, "auto", "#main tbody tr:nth-child(-n+2)")

    page.evaluate("go('agents')")
    page.wait_for_selector("#main tr[data-agent]")
    wanted = {a["id"]: a for a in roster.values() if a.get("process_id") in of}
    shown = page.eval_on_selector_all(
        "#main tr[data-agent]", "els=>els.map(e=>[e.dataset.agent,...[...e.children].map(c=>c.textContent)])")
    assert sorted(r[0] for r in shown) == sorted(wanted)
    for agent_id, name, _kind, _process, version, level in shown:
        can = wanted[agent_id]["actions"]
        assert version == "—" and agent_id not in name and "_" not in name, name
        if can:
            assert name.split("可做的動作：")[1] == "、".join(actions[a] for a in can), agent_id
            levels = sorted({grants[a]["level"] for a in can})
            assert level == "～".join(f"L{n}" for n in sorted({levels[0], levels[-1]})), (agent_id, level)
        else:
            assert "沒有直接執行的動作" in name and level == "—", name
    assert _others(page, "#main tr[data-real]") == _original(page, "agents", "#main tbody tr:nth-child(-n+2)")
    assert problems == []
