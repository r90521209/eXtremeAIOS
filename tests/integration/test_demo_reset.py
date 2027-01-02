"""XAIOS-346: one button in the operator console starts a clean demo round.

Spec: docs/specs/ops-console.md section 5.17. Real HTTP with the demo token, port 0, temporary data directories. One
test per acceptance criterion (D45).
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import anyio
import pytest
from aios.adapters.erp.mock import db as erp_db
from aios.adapters.erp.mock import sim_clock
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import context
from aios.console import ConsoleService, demo_round
from aios.console.demo_round import MARKER
from aios.console.mcp_agent import TENANT
from aios.console.script_mode import CaseContext, Done, Outcome
from aios.console.scripts import SCRIPTS
from playwright.sync_api import Page, expect
from test_console_portal import _in_browser, _watch
from test_demo_operator_console import (
    STAGE_TIMEOUT,
    _request,
    _start,
    _waiting,
    data_dir,  # noqa: F401  (fixture)
)
from test_demo_script_mode import Demo, until

CREDIT_NOTE = "等待信用主管核准超額放行"
TOWER = "() => [...document.querySelectorAll('#main tbody tr')].map(r => r.children[1].textContent)"


def _files(root: Path) -> dict[str, bytes]:
    """Every file below ``root`` with its content; the server logs of the scripts are left out."""
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*"))
            if p.is_file() and "logs" not in p.parts}


def _kept(round_dir: Path) -> dict[str, object]:
    """What a round holds: every evidence chain byte for byte and the content of every database."""
    content: dict[str, object] = dict(_files(round_dir / "evidence"))
    for path in sorted(round_dir.glob("*.sqlite")):
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as db:
            content[path.name] = list(db.iterdump())
    return content


def _state(service: ConsoleService) -> dict:
    status, state = _request(service, "GET", "/demo/state")
    assert status == 200, state
    return state


def _case(service: ConsoleService, case_id: str) -> dict:
    return next(c for c in _state(service)["cases"] if c["case_id"] == case_id)


# --- AC1 ----------------------------------------------------------------------------------------------


def test_reset_returns_to_a_clean_state_and_a_case_runs_again(data_dir: Path) -> None:  # noqa: F811
    with ConsoleService("demo", port=0).start() as service:
        assert (data_dir / MARKER).is_file()
        # One case that ended (approved, shipped) and one that stands at its approval point.
        finished = _start(service, "S04")[1]["case_id"]
        _waiting(service, finished)
        approval = _case(service, finished)["approval_id"]
        status, answer = _request(service, "POST", f"/demo/approvals/{approval}/decision",
                                  {"decision": "approved", "pressed_by": "CFO"})
        assert status == 200, answer
        runner = service._demo_session.runner
        runner.nudge()
        until(runner, finished, ("done",))
        waiting = _start(service, "S04")[1]["case_id"]
        _waiting(service, waiting)
        ledger = data_dir / "runs" / "runs.jsonl"
        ledger.parent.mkdir()
        ledger.write_text(json.dumps({"case_id": finished, "total_cost_usd": 1.25}) + "\n", encoding="utf-8")
        spent = ledger.read_bytes()
        held = _kept(data_dir)
        assert "erp.sqlite" in held and f"{waiting}.jsonl" in held, sorted(held)
        _in_browser(lambda page: _reset_on_screen(service, page, data_dir, (finished, waiting), runner, spent, held))


def _reset_on_screen(service: ConsoleService, operator: Page, data_dir: Path, old: tuple[str, str],  # noqa: F811
                     old_runner, spent: bytes, held: dict[str, object]) -> None:
    base, token = f"http://127.0.0.1:{service.port}", service.demo_token
    product = operator.context.new_page()
    problems = _watch(operator)
    operator.goto(f"{base}/console#demo={token}")
    product.goto(f"{base}/#demo={token}")
    product.evaluate("go('tower')")
    product.wait_for_function(f"() => ({TOWER})()[3] !== '17'", timeout=30_000)
    product.evaluate("go('txflow')")
    expect(product.locator("[data-act=realTab]")).to_have_count(2, timeout=30_000)
    product.locator("#real-tx [data-state=awaiting_approval], #real-tx .st").first.click()
    expect(product.locator("#drawer.on")).to_be_visible()
    product.evaluate("window.__sameDocument = true")
    before = service.api.overview()["tiles"]["gateway_today"]
    assert before["passed"] > 0 and before["sent_to_human"] > 0, before

    operator.click("#reset")
    expect(operator.locator("#confirm")).to_contain_text("目前沒有正在執行的真實 Agent")
    expect(operator.locator("#confirm")).not_to_contain_text("null")
    assert not (data_dir.parent / "previous").exists()  # nothing happens before the confirmation
    operator.click("#confirm-yes")
    expect(operator.locator("#outcome")).to_contain_text("已重來", timeout=120_000)
    expect(operator.locator("#opened article")).to_have_count(0)

    # The product page follows by itself: no system case, the drawer of the old case closed, the start numbers.
    expect(product.locator("[data-act=realTab]")).to_have_count(0, timeout=30_000)
    expect(product.locator("#drawer.on")).to_have_count(0)
    assert product.evaluate("window.__sameDocument === true") and "重來" not in product.content()
    product.evaluate("go('tower')")
    product.wait_for_function(f"() => JSON.stringify(({TOWER})()) === JSON.stringify(['1,284','3','1','17'])")
    tiles = service.api.overview()["tiles"]
    assert tiles["gateway_today"]["since"] > before["since"]  # the numbers count from this round
    assert [tiles["gateway_today"][k] for k in ("passed", "blocked", "sent_to_human")] == [0, 0, 0]
    assert tiles["completed_since_start"] == 0 and tiles["pending_approvals"] == 0
    assert service.api.health()["sources_readable"] == dict.fromkeys(("tracker", "gateway", "erp", "evidence"), True)

    # The clock is today and the budget period covers it.
    today = datetime.now(UTC).astimezone().date()
    assert sim_clock.ErpClock().now().astimezone().date() == today
    with closing(erp_db.connect_readonly()) as db:
        periods = {row[0] for row in db.execute("SELECT period FROM cost_centers")}
    assert str(today.year) in periods and str(sim_clock.ErpClock().now().year - 1) not in periods, periods

    # The old data is complete under previous/, the ledger and the token are as before, no old script is left.
    [kept] = (data_dir.parent / "previous").iterdir()
    assert (kept / TENANT / MARKER).is_file() and (kept / TENANT / "erp.sqlite").is_file()
    assert all((kept / TENANT / "evidence" / f"{case_id}.jsonl").is_file() for case_id in old)
    assert _kept(kept / TENANT) == held  # complete: nothing of the old round was lost or rewritten
    assert (kept / TENANT / "runs" / "runs.jsonl").read_bytes() == spent
    assert (data_dir / "runs" / "runs.jsonl").read_bytes() == spent
    assert LocalTrackerAdapter().search(type="case") == [] and service.demo_token == token
    assert old_runner.status(old[1]).state == "stopped"

    # The same case runs again up to the same approval point.
    again = _start(service, "S04")[1]["case_id"]
    _waiting(service, again)
    assert _case(service, again)["note"] == CREDIT_NOTE
    expect(product.locator("[data-act=realTab]")).to_have_count(0)  # the tower page is open
    product.evaluate("go('txflow')")
    expect(product.locator("[data-act=realTab]")).to_have_count(1, timeout=30_000)
    # While a reset runs, the data interface answers 503 (spec 5.17) and the browser logs exactly this line for it.
    resetting = "console error: Failed to load resource: the server responded with a status of 503 (Service Unavailable)"
    assert not [p for p in problems if p != resetting], problems


# --- AC2 ----------------------------------------------------------------------------------------------


def test_reset_refuses_when_it_is_not_safe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                           data_dir: Path) -> None:  # noqa: F811
    confirmed = {"confirm": True}
    # A data directory the demo did not create: no marker file.
    unmarked = tmp_path / "unmarked" / TENANT
    unmarked.mkdir(parents=True)
    (unmarked / "keep.txt").write_text("somebody's data", encoding="utf-8")
    monkeypatch.setenv("AIOS_DATA_DIR", str(unmarked.parent))
    context._reset_for_tests()
    with ConsoleService("demo", port=0).start() as service:
        before = _files(unmarked.parent)
        status, answer = _request(service, "POST", "/demo/reset", confirmed)
        assert status == 409 and "示範標記檔" in answer["reason"], answer
        status, answer = _request(service, "POST", "/demo/reset", {"confirm": "yes"})
        assert status == 400 and "確認" in answer["reason"], answer
    assert _files(unmarked.parent) == before and not (unmarked / MARKER).exists()

    # A script case that does not stop.
    entered, release = threading.Event(), threading.Event()

    async def stuck(ctx: CaseContext) -> Outcome:
        entered.set()
        await anyio.to_thread.run_sync(release.wait)
        return Done("案件結案")

    monkeypatch.setitem(SCRIPTS, "S04", replace(SCRIPTS["S04"], stages=(stuck,)))
    monkeypatch.setenv("AIOS_DATA_DIR", str(data_dir.parent))
    context._reset_for_tests()
    with ConsoleService("demo", port=0).start() as service:
        case_id = _start(service, "S04")[1]["case_id"]
        assert entered.wait(STAGE_TIMEOUT)
        before = _files(data_dir.parent)
        status, answer = _request(service, "POST", "/demo/reset")
        assert status == 400, answer
        service.rounds.stop_timeout = 3
        with ThreadPoolExecutor(1) as other:
            first = other.submit(_request, service, "POST", "/demo/reset", confirmed)
            while _request(service, "GET", "/api/overview")[0] != 503:  # the reset refuses new requests
                assert not first.done(), first.result()
            assert _request(service, "GET", "/api/overview")[1] == {"error": "resetting", "reason": "重來中"}
            assert _request(service, "POST", "/demo/cases", {"case": "S04", "mode": "script"})[0] == 503
            assert _request(service, "POST", "/demo/reset", confirmed)[0] == 503  # a second one at the same time
            status, answer = first.result()
        assert status == 409 and "停不下來" in answer["reason"] and case_id in answer["reason"], answer
        assert _files(data_dir.parent) == before and not (data_dir.parent / "previous").exists()
        assert _case(service, case_id)["state"] == "running"  # and the service goes on as before
        assert _request(service, "GET", "/api/overview")[0] == 200
        release.set()
        until(service._demo_session.runner, case_id, ("done",))

        # A component that fails while stopping: given up, what was halted goes on, the gate opens.
        broken = _Broken()
        service.register_round_component(broken)
        service.rounds.stop_timeout = 90
        before = _files(data_dir.parent)
        status, answer = _request(service, "POST", "/demo/reset", confirmed)
        assert status == 500 and "RuntimeError" in answer["reason"] and "資料沒有改變" in answer["reason"], answer
        assert broken.resumed and not service._demo_session.runner._paused.is_set()
        assert _files(data_dir.parent) == before and _request(service, "GET", "/api/overview")[0] == 200
        service.rounds.components.remove(broken)

        # The old data is moved but the new data cannot be built: the pages are still told to drop the old round.
        def no_seed(*args: object) -> None:
            raise RuntimeError("no seed")

        monkeypatch.setattr(demo_round, "_seed", no_seed)
        started = service.started_at
        status, answer = _request(service, "POST", "/demo/reset", confirmed)
        assert status == 500 and "previous/" in answer["reason"], answer
        assert service.started_at > started and service.api.started_at == service.started_at
        assert _state(service)["cases"] == [] and _request(service, "GET", "/api/overview")[0] == 200


class _Broken:
    name = "壞掉的元件"
    resumed = False

    def running_agents(self) -> list[str]:
        return []

    def halt(self, deadline: float) -> list[str]:
        raise RuntimeError("cannot halt")

    def resume(self) -> None:
        self.resumed = True


# --- AC3 ----------------------------------------------------------------------------------------------

CHINESE = re.compile(r"[一-鿿]")
ENGLISH_SENTENCE = re.compile(r"(?:\b[A-Za-z]{2,}\b[ ,]+){3}\b[A-Za-z]{2,}\b")  # four English words in a row


def written_by_ai(case_id: str) -> dict[str, list[str]]:
    """What the scripts wrote about a case: decisions and reviews, rationales, step notes (of the current context)."""
    tracker = LocalTrackerAdapter()
    chain = context.get_context().data_dir / "evidence" / f"{case_id}.jsonl"
    records = [json.loads(line) for line in chain.read_text(encoding="utf-8").splitlines()]
    items = [tracker.get(case_id)] + [i for kind in ("step", "approval", "exception")
                                      for i in tracker.search(type=kind, case_id=case_id)]
    agents = {c["author"]: None for i in items for c in tracker.get_comments(i["id"])
              if c["author"].startswith(("o2c-", "p2p-", "assurance-"))}
    return {
        "decisions": [r["summary"] for r in records if r["kind"] == "decision"],
        "reviews": [f for r in records if r["kind"] == "independent_review" for f in r["data"]["findings"]],
        "rationales": [r["data"]["rationale"] for r in records if r["kind"] == "approval" and "rationale" in r["data"]],
        "approval items": [line[2:] for i in items if i["type"] == "approval"
                           for line in i["summary_md"].splitlines() if line.startswith("> ")],
        "notes": [c["body"] for i in items for c in tracker.get_comments(i["id"]) if c["author"] in agents],
    }


def not_chinese(written: dict[str, list[str]]) -> list[tuple[str, str]]:
    """The texts of :func:`written_by_ai` that are not in Traditional Chinese."""
    return [(kind, text) for kind, texts in written.items() for text in texts
            if not CHINESE.search(text) or ENGLISH_SENTENCE.search(text)]


def _written(demo: Demo, case_id: str) -> dict[str, list[str]]:
    with demo.agent.in_context():
        return written_by_ai(case_id)


def test_script_rationales_are_in_traditional_chinese(tmp_path: Path) -> None:
    demo = Demo(tmp_path)
    try:
        for key in ("S01", "P01"):
            case_id = demo.runner.start(key)
            assert demo.walk(case_id), key  # it had at least one approval
            written = _written(demo, case_id)
            assert all(written.values()), (key, written)
            assert not not_chinese(written), (key, not_chinese(written))
        with demo.agent.in_context():  # the employee's words name the day the requisition asks for
            asked = LocalTrackerAdapter().get(case_id)["facts"]["requisition"]
        assert f"{asked['needed_by'][5:7]}/{asked['needed_by'][8:]} 前到廠" in asked["raw_text"], asked
    finally:
        demo.runner.close()
