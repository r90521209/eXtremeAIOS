"""XAIOS-315: the portal's numbers grow by what really happened, the mail centre lists the mails the system sent, and
the prototype's dates follow the day the console starts.

Spec: docs/specs/ops-console.md section 5.14. One test per acceptance criterion (D45). A headless Chromium on a console
with a temporary data directory and a dynamic port. The portal reads the data interface again ten seconds after the
last read; the tests wait for that, they do not reload.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest
from aios.adapters.erp.mock import sim_clock
from aios.adapters.erp.mock.writes_p2p import P2pErpWriter
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import clock, context
from aios.console import ConsoleService
from fake_agent import CUSTOMER, SALES, TENANT, FakeAgent, quote_payload
from playwright.sync_api import Page
from test_console_portal import PROTOTYPE, _in_browser, _watch

DAY = date(2027, 3, 15)  # another month and year than the prototype's "today"
PROTOTYPE_DAY = date(2026, 12, 27)
TOWER = "() => [...document.querySelectorAll('#main tbody tr')].map(r => r.children[1].textContent)"


@pytest.fixture
def agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeAgent]:
    """A fresh ERP on the data directory that this process and the console use too."""
    made = FakeAgent(tmp_path)
    made.reset_erp()
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(made.data_root))
    monkeypatch.setenv("AIOS_MODE", "build")
    context._reset_for_tests()
    yield made
    context._reset_for_tests()


# --- AC1 ----------------------------------------------------------------------------------------------


def _close(agent: FakeAgent, title: str) -> None:
    case_id = agent.create_case(title)
    with agent.in_context():
        adapter = LocalTrackerAdapter()
        adapter.transition(case_id, "closed", adapter.get(case_id)["version"])


def _gateway_work(agent: FakeAgent, title: str, *, send_to_person: bool) -> None:
    """One action refused by an invariant; then one sent to a person, or else one refused by permission."""
    case_id = agent.create_case(title)

    async def script(a: FakeAgent) -> None:
        await a.inquiry(case_id)
        step = await a.claim(await a.open_step(case_id, "quote"))
        target = {"case_id": case_id, "step_item_id": step["id"]}
        refused = await a.write("gateway", "simulate_action", SALES, action_type="quote.issue", **target,
                                payload=quote_payload(12.0, a.customer, a.qty, "net90", a.product))  # not allowed
        assert refused["state"] == "rejected", refused
        payload = quote_payload(10.2, a.customer, a.qty, a.terms, a.product)  # 15 percent off: a person must approve
        if send_to_person:
            simulated = await a.write("gateway", "simulate_action", SALES, action_type="quote.issue", **target,
                                      payload=payload)
            submitted = await a.write("gateway", "submit_action", SALES, action_id=simulated["action_id"],
                                      rationale="報價需業務主管核准")
            assert submitted["state"] == "pending_approval", submitted
        else:
            denied = await a.call("gateway", "simulate_action", {
                "actor": SALES, "run_id": a.run_id, "action_type": "invoice.issue", "payload": {}, **target})
            assert denied["error"]["code"] == "NOT_IN_ROSTER", denied

    with ThreadPoolExecutor(1) as other:  # the browser's thread has an event loop of its own
        other.submit(agent.run, script).result()


def _number(page: Page, go: str, script: str, expected: object) -> None:
    page.evaluate(f"go('{go}')")
    page.wait_for_function(f"want => JSON.stringify(({script})()) === JSON.stringify(want)", arg=expected, timeout=25000)


def test_tower_and_home_numbers_grow_by_what_really_happened(agent: FakeAgent) -> None:
    # Before this start: one closed case, one refusal by policy and one by permission. None of them may count.
    _close(agent, "啟動前已結案")
    _gateway_work(agent, "啟動前被擋下", send_to_person=False)
    with ConsoleService("normal", port=0, readonly_selfcheck=False).start() as service:
        _in_browser(lambda page: _check_numbers(service, page, agent))


def _check_numbers(service: ConsoleService, page: Page, agent: FakeAgent) -> None:
    problems = _watch(page)
    page.goto(f"http://127.0.0.1:{service.port}/")
    done = "() => document.querySelectorAll('#main tbody tr')[1].children[1].textContent"
    open_items = "() => document.querySelectorAll('#main .kpi .v')[2].textContent"
    _number(page, "tower", TOWER, ["1,284", "3", "1", "17"])
    _number(page, "aopHome", done, "128 件")
    _number(page, "dash", open_items, "6 項")
    page.evaluate("go('tower')")

    _gateway_work(agent, "啟動後的案件", send_to_person=True)
    _close(agent, "啟動後結案")
    page.wait_for_function(f"() => ({TOWER})()[3] === '18'", timeout=25000)  # the page reads again by itself
    assert page.evaluate(TOWER) == ["1,284", "4", "1", "18"]
    assert page.locator("#data-note").inner_text() == ""
    _number(page, "aopHome", done, "129 件")
    _number(page, "dash", open_items, "7 項")
    _number(page, "ws", "() => document.querySelectorAll('#main .kpi .v')[1].textContent", "129")  # same number

    (agent.data_root / TENANT / "gateway" / "actions.sqlite").rename(agent.data_root / "actions.away")
    problems_before = list(problems)
    page.reload()
    page.wait_for_selector("#real-ws")
    page.evaluate("go('tower')")
    assert page.evaluate(TOWER) == ["1,284", "3", "1", "17"]
    assert "動作閘道" in page.locator("#data-note").inner_text()
    assert problems_before == []


# --- AC2 ----------------------------------------------------------------------------------------------

SCRIPT = "<script>window.__pwned=1</script><img src=x onerror=\"window.__pwned=2\">"
ACCOUNT = "0000-1111-0001"  # a vendor account of the seed: the data interface masks it
OLDER = {"subject": "交期確認", "body": "您好：\n本週出貨。"}
NEWER = {"subject": "請回覆 " + SCRIPT, "body": f"匯款帳號 {ACCOUNT}\n{SCRIPT}"}


def test_mail_center_lists_sent_mail_first_as_plain_text(agent: FakeAgent) -> None:
    case_id = agent.create_case("信件案件")
    with agent.in_context():
        writer = P2pErpWriter()
        writer.outbox_send("mail-1", case_id=case_id, to_customer_id=CUSTOMER, template="free_text", variables=OLDER)
        writer.outbox_send_supplier("mail-2", case_id=case_id, to_supplier_id="S-3003", template="free_text",
                                    variables=NEWER)
    with ConsoleService("normal", port=0, readonly_selfcheck=False).start() as service:
        _in_browser(lambda page: _check_mail(service, page))


def _check_mail(service: ConsoleService, page: Page) -> None:
    problems = _watch(page)
    page.goto(f"http://127.0.0.1:{service.port}/")
    page.evaluate("go('mail')")
    page.wait_for_selector("#main tr[data-mail]")
    sent = page.evaluate("fetch('/api/outbox').then(r => r.json())")
    rows = page.locator("#main table").last.locator("tbody tr")
    cells = [rows.nth(i).locator("td").all_text_contents() for i in range(rows.count())]
    newer, older = sent["messages"]  # the data interface lists the newest first
    for row, message, sender, subject in zip(cells, (newer, older), ("p2p", "o2c"), (NEWER, OLDER)):
        assert row[0] == f"{sender}.agent@ai.tpm.com.tw" and row[1] == message["recipient"], row
        assert row[3] == subject["subject"] and row[4] == "已寄出本次寄出", row
    assert len(cells) == 4 and "AI CFO 財務長" in cells[2][1] and "PO-P-0410" in cells[3][3], cells  # the prototype's
    for i, want in enumerate((NEWER, OLDER)):
        rows.nth(i).click()
        body = page.locator("#modal .card").text_content()
        assert body == want["body"].replace(ACCOUNT, "**********0001"), body
        page.locator("#modal .x").click()
    assert ACCOUNT not in page.content()
    assert page.evaluate("window.__pwned === undefined")
    assert page.evaluate("[...document.querySelectorAll('#main script, #main img, #modal script, #modal img')].length") == 0
    assert problems == []


# --- AC3 ----------------------------------------------------------------------------------------------

# A full date, a month, or month-day; not part of a document number (TXN-O2C-26-0091, INV-2026-1186).
DATES = re.compile(r"(?<![A-Za-z0-9-])(?:\d{4}-\d[\d?](?:-\d\d)?(?:～\d\d)?|\d\d-\d\d)(?![A-Za-z0-9-])")
# Accounting months and month ends follow the calendar of the day the console starts, not a number of days.
ACCOUNTING = {"2026-12": "2027-03", "2026-12-01": "2027-03-01", "2026-11": "2027-02", "2026-11-30": "2027-02-28",
              "2026-12-30": "2027-03-30", "2026-10": "2027-01"}


def _expected(token: str) -> str:
    """What a date of the prototype must read when the console starts on ``DAY``."""
    if token in ACCOUNTING:
        return ACCOUNTING[token]
    if "～" in token:  # "2026-12-18～19": both ends fall in one month on DAY as well
        first, last = token.split("～")
        return _expected(first) + "～" + _expected(first[:8] + last)[8:]
    if "?" in token:  # the unreadable month digit of a scanned document
        moved = _expected(token.replace("?", "3"))
        return moved[:6] + "?" + moved[7:]
    full = len(token) == 10
    moved = (date.fromisoformat(token if full else f"2026-{token}") + (DAY - PROTOTYPE_DAY)).isoformat()
    return moved if full else moved[5:]


def _screens(page: Page) -> dict[str, list[str]]:
    """The dates shown on every page that is not a process page, and in the panels that show dates."""
    shown: dict[str, list[str]] = {}

    def read(name: str, selector: str = "#main") -> None:
        shown[name] = DATES.findall(page.locator(selector).inner_text())

    for name in sorted(page.evaluate("Object.keys(PAGES)")):
        if name != "proc":
            page.evaluate(f"go('{name}')")
            read(name)
    page.evaluate("go('intake')")
    for tab in ("O2C", "P2P"):
        page.evaluate(f"otab='{tab}';render()")
        read(f"intake {tab}")
    page.evaluate("otab='inbox';render()")
    for doc in ("IB1", "IB3"):
        page.evaluate(f"showDoc('{doc}')")
        read(f"document {doc}", "#drawer")
    shown["confirmed delivery"] = [page.input_value("#dd")]
    page.evaluate("ordShow('DOC-O2C-0013')")
    read("order", "#drawer")
    return shown


def test_prototype_dates_follow_the_start_day(agent: FakeAgent) -> None:
    # The real case happens today (the machine's clock), with the ERP's simulated clock set to the same day.
    with agent.in_context():
        sim_clock.advance(days=(datetime.now(UTC).astimezone().date() - date(2026, 11, 16)).days)
    case_id = agent.create_case("當天的訂單詢價")
    agent.run(lambda a: a.to_order(case_id, 12.0))
    # Two consoles: one started today for the real case, one started on a chosen day for the prototype's dates.
    noon = datetime.combine(DAY, datetime.min.time(), UTC) + timedelta(hours=12)
    with clock.use_clock(clock.FixedClock(noon)):
        pinned = ConsoleService("normal", port=0, readonly_selfcheck=False)
    with pinned.start(), ConsoleService("normal", port=0, readonly_selfcheck=False).start() as today:
        _in_browser(lambda page: _check_dates(today, pinned, page))


def _check_dates(today: ConsoleService, pinned: ConsoleService, page: Page) -> None:
    problems = _watch(page)
    page.goto(f"http://127.0.0.1:{today.port}/")
    page.evaluate("go('txflow')")
    page.wait_for_selector("#real-tx")
    events = page.locator("#real-tx [data-event]").all_inner_texts()
    start_day = page.evaluate("BASE_DAY")
    assert events and all(DATES.findall(text) == [start_day] for text in events), (start_day, events)
    page.goto(f"http://127.0.0.1:{pinned.port}/")
    page.evaluate("go('txflow')")
    page.wait_for_selector("#real-tx")
    original = page.context.new_page()
    original.goto((PROTOTYPE / "src" / "index.html").as_uri())
    page.evaluate("ACT.setTx(null,null,0)")  # the prototype's own transaction, as the original shows it
    ours, theirs = _screens(page), _screens(original)
    assert sum(len(found) for found in theirs.values()) > 50, theirs
    for name, found in theirs.items():
        assert ours[name] == [_expected(token) for token in found], name
    page.evaluate("go('fees')")
    assert f"截止時點：{DAY.isoformat()} 18:00:00" in page.locator("#main").inner_text()  # the prototype's "today"
    assert problems == []
