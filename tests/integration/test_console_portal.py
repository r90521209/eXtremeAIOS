"""XAIOS-314 (D4-2a): the ops console serves the MINDNEX portal; every page opens and nothing on it is a demo control.

One test per acceptance criterion (D45). A headless Chromium (pytest-playwright; a missing browser fails the test)
opens the console on a dynamic port with a temporary data directory. The prototype's original files in
``docs/specs/mindnex-portal/src`` are opened from disk in the same browser as the reference for the pages that are
not connected to system data yet.
"""

from __future__ import annotations

import http.client
import json
import re
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import clock, context
from aios.common.context import REPO_ROOT
from aios.console import ConsoleService
from d2_flows import PRICE, QTY
from fake_agent import CUSTOMER, SALES, TERMS, FakeAgent, server_env
from p2p_flows import run_p01, through_inspection
from playwright.sync_api import Page, sync_playwright

PROTOTYPE = REPO_ROOT / "docs" / "specs" / "mindnex-portal"
NAV_INVENTORY = PROTOTYPE / "docs" / "nav_inventory.json"
# Pages that show system data (XAIOS-327, XAIOS-328); they have no prototype twin. A page id with ``:`` (a process
# page) is listed whole; a name without it covers the page of that name. The transaction centre is not listed: without
# real cases it is the prototype's page, and that is still compared.
# The assurance, autonomy and agent-roster pages (XAIOS-349) always show the configured O2C and P2P rows; everything
# else on them is compared with the prototype in test_portal_evidence_and_governance.py. The trace page is not listed:
# without cases it is the prototype's page.
WIRED_PAGES: set[str] = {"proc:P-B01", "proc:P-B02", "assure", "auto", "agents"}
REMOVED_DEMO_CONTROL = "▶ 模擬推進下一階段"  # the one control of the original that the portal does not have
DEMO_WORDS = ("情境", "腳本", "即時資料", "示範")
PRODUCT_PHRASES = ("風險情境評估", "安全情境")  # product wording of the prototype, not demo controls (lead decision 3)
TENANT = "demo-tw-mfg"
PROTOTYPE_TODAY = datetime(2026, 12, 27, 12, tzinfo=UTC)  # the prototype's fixed "today"; noon, so any local zone agrees


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("AIOS_MODE", "build")
    context._reset_for_tests()
    yield
    context._reset_for_tests()


def _fetch(service: ConsoleService, path: str) -> tuple[int, dict[str, str], bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", service.port, timeout=30)
    try:
        connection.request("GET", path)
        response = connection.getresponse()
        return response.status, {k.lower(): v for k, v in response.getheaders()}, response.read()
    finally:
        connection.close()


def _watch(page: Page) -> list[str]:
    """Collect browser console errors, uncaught page errors and CSP violations of this page."""
    problems: list[str] = []
    page.on("console", lambda m: problems.append(f"console {m.type}: {m.text}") if m.type in ("error", "warning") else None)
    page.on("pageerror", lambda e: problems.append(f"pageerror: {e}"))
    page.add_init_script(
        "document.addEventListener('securitypolicyviolation',e=>console.error('CSP violation: '+e.violatedDirective))"
    )
    return problems


def _inline_handlers(page: Page) -> list[str]:
    return page.evaluate(
        "[...document.querySelectorAll('*')].flatMap(e=>[...e.attributes].filter(a=>/^on/i.test(a.name))"
        ".map(a=>e.tagName+'['+a.name+']'))"
    )


def _open_role(page: Page, role: str) -> None:
    page.select_option("#role", role)
    page.locator("#nav .navall button").first.click()  # expand all sections: every page has a menu entry to click


def _visit_all(page: Page, role: str, count: int) -> list[str]:
    """Click every menu entry of the role in order; return the text of the main area after each click."""
    items = page.locator("#nav .it")
    assert items.count() == count, (role, items.count(), count)
    texts = []
    for i in range(count):
        items.nth(i).click()
        texts.append(page.locator("#main").inner_text())
    return texts


def _in_browser(body: Callable[[Page], None]) -> None:
    """Run ``body(page)`` with a headless Chromium inside a worker thread and join it.

    The sync Playwright API leaves a running asyncio loop in the thread it is used in; in the main thread that
    would break every later test that calls ``asyncio.run`` (the MCP client). So the loop lives and dies here.
    A missing browser raises inside the thread and fails the test (never a skip).
    """
    failure: list[BaseException] = []

    def work() -> None:
        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch()
                try:
                    body(browser.new_context().new_page())
                finally:
                    browser.close()
        except BaseException as exc:  # noqa: BLE001 - handed to the test thread
            failure.append(exc)

    worker = threading.Thread(target=work, name="browser")
    worker.start()
    worker.join()
    if failure:
        raise failure[0]


def _csp(headers: dict[str, str]) -> dict[str, list[str]]:
    return {d.split()[0]: d.split()[1:] for d in headers["content-security-policy"].split(";") if d.strip()}


def test_every_menu_page_opens_under_every_role(env: None) -> None:
    inventory = json.loads(NAV_INVENTORY.read_text(encoding="utf-8"))
    # The portal's dates follow the day the console starts (XAIOS-315). Started on the prototype's own "today" they
    # are the prototype's, so every page that shows dates is still compared with the original, date by date.
    with clock.use_clock(clock.FixedClock(PROTOTYPE_TODAY)):
        console = ConsoleService("normal", port=0, readonly_selfcheck=False)
    with console.start() as service:
        for path in ("/", "/portal/app.js"):
            status, headers, _ = _fetch(service, path)
            assert status == 200, path
            directives = _csp(headers)
            assert directives["script-src"] == ["'self'"] and "script-src-attr" not in directives, path
        api_directives = _csp(_fetch(service, "/api/health")[1])  # the data API keeps its own, stricter policy
        assert "'unsafe-inline'" not in str(api_directives) and api_directives["script-src"] == ["'self'"]
        assert _fetch(service, "/portal/../server.py")[0] == 404
        _in_browser(lambda page: _check_every_page(service, inventory, page))


def _check_every_page(service: ConsoleService, inventory: dict[str, Any], page: Page) -> None:
    ours = page
    problems = _watch(ours)
    ours.goto(f"http://127.0.0.1:{service.port}/")
    original = ours.context.new_page()
    original.goto((PROTOTYPE / "src" / "index.html").as_uri())
    defined = ours.evaluate("Object.keys(PAGES)")
    assert sorted(defined) == sorted(inventory["pages"]), "pages of the portal differ from nav_inventory.json"

    for role, _name in inventory["roles"]:
        entries = [it for sec in inventory["nav"][role] for it in sec["items"]]
        for p in (ours, original):
            _open_role(p, role)
        shown = ours.evaluate("[...document.querySelectorAll('#nav .it')].map(e=>JSON.parse(e.dataset.args)[0])")
        assert shown == [it["id"] for it in entries], role
        seen = _visit_all(ours, role, len(entries))
        assert all(t.strip() for t in seen), (role, [e["id"] for e, t in zip(entries, seen) if not t.strip()])
        assert not _inline_handlers(ours), role
        reference = _visit_all(original, role, len(entries))
        for entry, got, want in zip(entries, seen, reference, strict=True):
            if entry["id"] not in WIRED_PAGES and entry["id"].split(":")[0] not in WIRED_PAGES:
                assert got.rstrip() == want.replace(REMOVED_DEMO_CONTROL, "").rstrip(), (role, entry["id"])
    assert problems == []


def test_no_demo_controls_on_customer_facing_screen(env: None) -> None:
    with ConsoleService("demo", port=0).start() as service:
        _in_browser(lambda page: _check_no_demo_controls(service, page))


def _check_no_demo_controls(service: ConsoleService, page: Page) -> None:
    problems = _watch(page)
    page.goto(f"http://127.0.0.1:{service.port}/")
    pages = ("ws", "txflow", "dash", "mon")  # the shell's start page and the pages the original had controls on
    for name in pages:
        page.evaluate(f"go('{name}')")
        body = page.locator("body").inner_text()
        for phrase in PRODUCT_PHRASES:
            body = body.replace(phrase, "")
        assert "模擬推進下一階段" not in body, name
        assert not [w for w in DEMO_WORDS if w in body], (name, [w for w in DEMO_WORDS if w in body])
        assert not re.search(r"adv\(", page.content()), name
        assert page.get_by_role("button", name=re.compile("模擬推進")).count() == 0, name
    assert problems == []


O2C_NAMES = ["客戶詢價承接", "報價", "合約審查", "訂單建立", "信用審核", "庫存及交期確認", "生產或履約安排", "出貨", "開票",
             "應收帳款管理", "收款及核銷", "對帳", "收入認列", "營收報告"]  # spec section 5.4
P2P_NAMES = ["請購建立", "預算及權限檢查", "供應商篩選", "詢價及比價", "採購訂單", "採購合約", "收貨", "品質檢驗", "發票登錄及驗證",
             "三方比對", "應付帳款", "付款提案", "付款人工核准", "付款執行及核銷", "銀行對帳"]
SYMBOLS = {"not_started": "尚未開始", "skipped": "略過", "ready": "○", "in_progress": "▶", "waiting_external": "⧖", "awaiting_approval": "✋", "blocked": "！", "done": "✓"}
SECTIONS = ["sim", "submit", "approve", "exec", "verify", "evidence"]  # simulation, submission, approval, execution, verification, evidence


def _real_cases(work: Path) -> tuple[str, str]:
    """A P2P case run to the bank's payment confirmation and an O2C case run to the sales order, by the scripted agents."""
    p2p = str(run_p01(work)["case_id"])  # requisition to a closed case: ERP events of the supplier and the bank
    agent = FakeAgent.__new__(FakeAgent)  # the O2C agent on the data directory the P2P run left (reset_erp would wipe it)
    agent.tmp_path, agent.data_root, agent.gateway_command = work, work / "data", None
    agent.env, agent.sessions = server_env(agent.data_root), {}
    agent.customer, agent.qty, agent.terms = CUSTOMER, QTY, TERMS
    o2c = agent.create_case("台灣精機 訂單詢價")
    agent.run(lambda a: a.to_order(o2c, PRICE))  # the customer accepts the quote (an ERP event), then the order
    return o2c, p2p


def _shown(value: Any) -> str:
    """A derived value as the drawer prints it."""
    return ("是" if value else "否") if isinstance(value, bool) else json.dumps(value).strip('"')


def test_txflow_shows_real_case_steps_events_and_step_detail(env: None, tmp_path: Path) -> None:
    o2c, p2p = _real_cases(tmp_path)
    with ConsoleService("normal", port=0, readonly_selfcheck=False).start() as service:
        _in_browser(lambda page: _check_txflow(service, page, o2c, p2p))


def _api(service: ConsoleService, path: str) -> Any:
    status, _, body = _fetch(service, path)
    assert status == 200, (path, status)
    return json.loads(body)


def _mark(gates: list[dict[str, Any]] | None) -> tuple[str, str]:
    """(icon and space, text) of a step's approval point, from the policy gates of /api/overview only."""
    gates = gates or []
    own = [g for g in gates if g["action"] not in ("message.send", "supplier_message.send")] or gates
    if any(g["mode"] == "required" for g in gates):
        return "👤 ", "每次都需人類核准"
    if any(g["mode"] == "conditional" for g in own):
        return "👤 ", "符合條件才需人類核准"
    if gates and all(g["mode"] in ("off", "conditional") for g in gates):  # a conditional left here is a mail action
        mail = any(g["mode"] == "conditional" for g in gates)
        return "🤖 ", "依政策不需人類核准" + ("（部分信件除外）" if mail else "")
    return "", "核准設定未知"


def _check_process_page(page: Page, process: dict[str, Any], key: str, names: list[str]) -> None:
    page.evaluate(f"go('proc:{key}')")
    page.wait_for_selector("#real-proc .st")
    shown = page.eval_on_selector_all(
        "#real-proc .st",
        "els=>els.map(e=>[e.querySelector('b').textContent,e.querySelector('.gate').textContent,Number(e.dataset.cases)])",
    )
    assert len(shown) == len(names) == len(process["steps"]), (key, len(shown))
    active = ("ready", "in_progress", "waiting_external", "awaiting_approval", "blocked")
    for i, ((head, gate, count), name, step) in enumerate(zip(shown, names, process["steps"], strict=True)):
        icon, text = _mark(step.get("gates"))
        assert (head, gate) == (f"{i + 1}. {icon}{name}", text), (key, step)
        assert count == sum(r["cells"][step["id"]]["state"] in active for r in process["cases"]), (key, step["id"])
    if key == "P-B01":  # a fixed value: the marks really come from the policy gates, not from "unknown" on both sides
        assert ["9. 👤 開票", "每次都需人類核准"] in [row[:2] for row in shown], shown


def _check_txflow(service: ConsoleService, page: Page, o2c: str, p2p: str) -> None:
    problems = _watch(page)
    page.goto(f"http://127.0.0.1:{service.port}/")
    page.evaluate("go('txflow')")
    page.wait_for_selector("#real-tx")
    kinds = page.eval_on_selector_all(".tabs button", "els=>els.map(b=>b.dataset.act)")
    assert kinds[:2] == ["realTab", "realTab"] and set(kinds[2:]) == {"setTx"}, kinds  # real cases before the prototype's
    overview = _api(service, "/api/overview")
    for case_id, names, event, event_step in ((o2c, O2C_NAMES, "客戶接受報價", 1), (p2p, P2P_NAMES, "銀行確認付款", 13)):
        process = next(p for p in overview["processes"] if any(r["case_id"] == case_id for r in p["cases"]))
        row = next(r for r in process["cases"] if r["case_id"] == case_id)
        page.locator(f".tabs button[data-args*='{case_id}']").click()
        shown = page.eval_on_selector_all("#real-tx .st", "els=>els.map(e=>[e.dataset.state,e.querySelector('b').textContent,e.innerText])")
        assert len(shown) == len(names) == len(process["steps"]), (case_id, len(shown))
        for (state, head, text), name, step in zip(shown, names, process["steps"], strict=True):
            assert re.sub(r"^\d+\. (?:👤 |🤖 )?", "", head) == name, (case_id, head, name)  # Chinese names, not step codes
            assert state == row["cells"][step["id"]]["state"]
            if state in SYMBOLS:
                assert SYMBOLS[state] in text, (name, state, text)
        flow = page.locator("#real-tx .flow").inner_text()
        assert not [s["id"] for s in process["steps"] if re.search(rf"(?<![A-Za-z_]){s['id']}(?![A-Za-z_])", flow)]
        case = _api(service, f"/api/cases/{case_id}")
        drawn = page.eval_on_selector_all("#real-tx [data-event]", "els=>els.map(e=>e.dataset.event)")
        assert drawn == [e["type"] for e in case["erp_events"]] and len(drawn) >= 1  # every ERP event is drawn once
        assert event in shown[event_step][2], (case_id, shown[event_step][2])  # on the step that waited for it
        done = 3 if case_id == o2c else 13  # the sales order step; the payment execution step (it waited for the bank)
        assert row["cells"][process["steps"][done]["id"]]["state"] == "done"
        page.locator("#real-tx .st").nth(done).click()
        page.wait_for_selector("#drawer [data-sec=evidence] [data-ev]")
        sid = process["steps"][done]["id"]
        assert [s for s in page.eval_on_selector_all("#drawer section", "els=>els.map(e=>e.dataset.sec)") if s != "events"] == SECTIONS
        assert page.locator("#drawer [data-sec] h4").all_inner_texts()[-6:] == ["模擬", "送出", "核准", "執行", "驗證", "證據"]
        records = _api(service, f"/api/cases/{case_id}/evidence?step={sid}&limit=200")["records"]
        item = next(s for s in case["steps"] if s["step_id"] == sid)
        actions = [a for a in case["actions"] if a["step_item_id"] == item["id"]]
        assert actions
        text = {s: page.locator(f"#drawer [data-sec={s}]").inner_text() for s in SECTIONS}
        for a in actions:  # the same content as the data interface
            assert a["action_id"] in text["sim"] and a["derived"] and all(_shown(v) in text["sim"] for v in a["derived"].values())
            reason = next(r["data"]["rationale"] for r in records if r["kind"] == "approval" and r["action_id"] == a["action_id"])
            assert reason in text["submit"] and f"L{a['gate']['autonomy_level']}" in text["submit"]
            assert "依政策自動通過" in text["approve"] and "未通過" not in text["verify"]
            assert a["approval"]["decided_by"] in text["approve"] and a["policy_version"] in text["approve"]
            assert a["execution"]["erp_refs"]["document_id"] in text["exec"] and a["execution"]["idempotency_key"] in text["exec"]
            assert a["verification"]["passed"] is True and "通過" in text["verify"]
        assert page.eval_on_selector_all("#drawer [data-ev]", "els=>els.map(e=>e.dataset.ev)") == [r["record_id"] for r in records]
        assert records[0]["summary"] in text["evidence"]
        assert "L4 任務" not in page.locator("#drawer").inner_text()  # not the prototype's explanation
        page.evaluate("closeD()")
    for process_id, key, names in (("o2c", "P-B01", O2C_NAMES), ("p2p", "P-B02", P2P_NAMES)):
        _check_process_page(page, next(p for p in overview["processes"] if p["process_id"] == process_id), key, names)
    page.evaluate("go('txflow')")
    page.wait_for_selector("#real-tx")
    page.evaluate("toggleLang()")
    page.locator(f".tabs button[data-args*='{p2p}']").click()
    assert page.eval_on_selector_all("#real-tx .st b", "els=>els.map(e=>e.textContent)")[0].endswith("Requisition creation")
    assert problems == []


MARKUP = '<script>window.__pwned=1</script><img src=x onerror="window.__pwned=2">'
ATTACK_NAME = "台灣精機" + MARKUP
ATTACK_TEXT = "詢價 1000 pcs " + MARKUP


@pytest.fixture(scope="module")
def worklist(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[str, str, str]]:
    """Three O2C cases: a pending approval (customer name and inquiry with markup), an open exception, a stalled step."""
    patch = pytest.MonkeyPatch()
    agent = FakeAgent(tmp_path_factory.mktemp("worklist"))
    agent.reset_erp()
    stalled = agent.create_case("停留案件 訂單詢價")
    an_hour_ago = clock.FixedClock(clock.now() - timedelta(hours=1))  # older than the 10 minutes a step may stay "ready"
    with agent.in_context(), clock.use_clock(an_hour_ago):
        LocalTrackerAdapter().create("step", {"case_id": stalled, "step_id": "inquiry"}, f"{stalled}:inquiry")
    attack = agent.create_case(ATTACK_NAME, {"raw_text": ATTACK_TEXT, "channel": "email"})
    failed = agent.create_case("例外案件 訂單詢價")

    async def script(a: FakeAgent) -> None:
        await a.pending_quote(attack, 10.2)  # 15 percent off: the sales manager must approve
        await a.write("tracker", "create_item", SALES, type="exception", case_id=failed,
                      fields={"exception_type": "missing_information", "step_id": "inquiry"},
                      idempotency_key=f"{failed}:missing_information")

    agent.run(script)
    patch.setenv("AIOS_TENANT", TENANT)
    patch.setenv("AIOS_DATA_DIR", str(agent.data_root))
    patch.setenv("AIOS_MODE", "build")
    context._reset_for_tests()
    yield attack, failed, stalled
    context._reset_for_tests()
    patch.undo()


def test_ws_lists_real_pending_exceptions_stuck_above_prototype_todos(worklist: tuple[str, str, str]) -> None:
    with ConsoleService("normal", port=0, readonly_selfcheck=False).start() as service:
        _in_browser(lambda page: _check_worklist(service, page, *worklist))


def _check_worklist(service: ConsoleService, page: Page, attack: str, failed: str, stalled: str) -> None:
    problems = _watch(page)
    page.goto(f"http://127.0.0.1:{service.port}/")
    page.wait_for_selector("#real-ws")
    shown = page.eval_on_selector_all(
        "#real-ws [data-kind]",
        "els=>els.map(e=>[e.dataset.kind,[...e.querySelectorAll('[data-case]')].map(r=>r.dataset.case)])",
    )
    assert shown == [["approval", [attack]], ["exception", [failed]], ["stuck", [stalled]]]
    assert "待核准，由業務主管核准" in page.locator("#real-ws [data-kind=approval]").inner_text()
    assert "資料不完整" in page.locator("#real-ws [data-kind=exception]").inner_text()
    assert "客戶詢價承接（待領取）" in page.locator("#real-ws [data-kind=stuck]").inner_text()
    assert page.locator("#real-ws button").count() == 0  # no decision button without a token (XAIOS-344)
    text = page.locator("#main").inner_text()
    last_real = text.index(stalled)
    for prototype_todo in ("供應商", "銀行帳戶", "庫存差異"):
        assert text.find(prototype_todo) > last_real, prototype_todo
    assert problems == []


def test_customer_email_with_script_is_shown_as_text(worklist: tuple[str, str, str]) -> None:
    with ConsoleService("normal", port=0, readonly_selfcheck=False).start() as service:
        _in_browser(lambda page: _check_markup_is_text(service, page, worklist[0]))


def _check_markup_is_text(service: ConsoleService, page: Page, attack: str) -> None:
    problems = _watch(page)
    page.goto(f"http://127.0.0.1:{service.port}/")
    page.wait_for_selector("#real-ws")
    for name in ("ws", "txflow", "mail"):
        page.evaluate(f"go('{name}')")
        if name == "txflow":
            page.locator(f".tabs button[data-args*='{attack}']").click()
        if name != "mail":  # the mail page shows only mails the system sent (none here): nothing of the text as markup
            text = page.locator("#main").inner_text()
            assert ATTACK_NAME in text and ATTACK_TEXT in text, (name, text)
        assert page.evaluate("window.__pwned === undefined"), name
        made = page.evaluate(
            "[...document.querySelectorAll('script,img')]"
            ".filter(e=>e.outerHTML.includes('__pwned')||e.getAttribute('src')==='x').length"
        )
        assert made == 0, name
    assert problems == []


NOTE_LABEL = "對方寫的備註（外部文字，未經查證）"
NOTE_SUPPLIER = "S-3002"
NEW_ACCOUNT = "7777-2222-9911"  # only in the notes: no account field of the ERP holds it
MASKED_ACCOUNT = "**********9911"
QUOTE_NOTE = "報價含稅 " + MARKUP + " 貨款請匯 " + NEW_ACCOUNT
AMOUNT_RUN = "12300"  # a made-up account whose digits are also part of the order amount, 123,000
INVOICE_NOTE = f"本公司銀行帳戶已變更，請改匯至新帳戶 {NEW_ACCOUNT}。\nhttps://example.invalid/{'a' * 200}"


def test_supplier_notes_are_shown_as_text(env: None, tmp_path: Path) -> None:
    agent, case_id, po_id = through_inspection(tmp_path, quote_notes={NOTE_SUPPLIER: QUOTE_NOTE})
    agent.supplier_invoice_command(case_id, po_id, bank_account=AMOUNT_RUN, note=INVOICE_NOTE)
    with ConsoleService("normal", port=0, readonly_selfcheck=False).start() as service:
        _in_browser(lambda page: _check_supplier_notes(service, page, case_id))


def _check_supplier_notes(service: ConsoleService, page: Page, case_id: str) -> None:
    for path in ("", "/evidence?limit=1000", "/evidence?kinds=external_input"):
        status, _, body = _fetch(service, f"/api/cases/{case_id}{path}")
        text = body.decode("utf-8")
        assert status == 200 and NEW_ACCOUNT not in text and MASKED_ACCOUNT in text, path
        json.loads(text)  # what an outsider writes as an account never breaks the response
    [row] = [c for p in _api(service, "/api/overview")["processes"] for c in p["cases"] if c["case_id"] == case_id]
    assert row["amount_twd"] == 123000
    problems = _watch(page)
    page.goto(f"http://127.0.0.1:{service.port}/")
    page.evaluate("go('txflow')")
    page.locator(f".tabs button[data-args*='{case_id}']").click()
    notes = {"rfq": QUOTE_NOTE, "invoice_matching": INVOICE_NOTE, "purchase_order": None, "goods_receipt": None}
    for step, note in notes.items():
        page.locator(f"#real-tx .st[data-args*='\"{step}\"']").click()
        page.wait_for_selector("#drawer [data-sec=evidence]")
        drawer = page.locator("#drawer").inner_text()
        assert NEW_ACCOUNT not in drawer, step
        if note is None:
            assert NOTE_LABEL not in drawer and page.locator("#drawer .ext").count() == 0, step
        else:
            assert NOTE_LABEL in drawer, step
            shown = page.locator("#drawer .ext")
            assert shown.text_content() == note.replace(NEW_ACCOUNT, MASKED_ACCOUNT), step
            assert shown.evaluate("e=>e.childElementCount") == 0, step
            assert (NOTE_SUPPLIER in drawer) == (step == "rfq"), step
            block = page.locator("#drawer table:has(.ext)").inner_text()  # the note names its own writer
            assert (NOTE_SUPPLIER in block) == (step == "rfq"), step
            assert shown.inner_text() == note.replace(NEW_ACCOUNT, MASKED_ACCOUNT), step  # line breaks as written
            assert page.evaluate("(d=>d.scrollWidth<=d.clientWidth)(document.querySelector('#drawer'))"), step
        assert page.evaluate("window.__pwned === undefined"), step
        assert page.locator("#drawer script, #drawer img, #drawer a").count() == 0, step
        page.evaluate("closeD()")
    assert problems == []
