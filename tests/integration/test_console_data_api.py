"""XAIOS-313 (D4-1): the ops console's read-only data API and the guards of the demo write routes.

One test per acceptance criterion (D45). The data directory is a temporary one filled by the scripted O2C and
P2P agents through the real MCP server subprocesses; the console runs in this process on a dynamic port.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import sqlite3
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
import yaml
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import context
from aios.common.config import load_for_service
from aios.console import ConsoleService, ConsoleStartError
from aios.evidence import chain
from aios.tracker.rules import TrackerRules
from fake_agent import SALES, TENANT
from p2p_agent import P2pAgent

ACCOUNT_A, ACCOUNT_B = "0000-1111-0001", "0000-1111-0002"  # vendor master accounts of the seed
UNKNOWN_ACCOUNT = "7777-8888-9999"  # in no master data: only the field name says it is an account
FAKE_SECRETS = {"AIOS_FAKE_API_KEY": "fake-credential-value-9f3a77", "FAKE_SERVICE_PASSWORD": "another-fake-value-51c2d8"}
DEMO_ROUTES = ("/demo/approvals/A-1/decision", "/demo/cases", "/demo/reset")


class World:
    """Facts about the prepared data directory."""

    agent: P2pAgent
    data: Path
    o2c: str
    p2p: str


def _request(
    service: ConsoleService, method: str, path: str, headers: dict[str, str] | None = None
) -> tuple[int, dict[str, str], bytes]:
    connection = http.client.HTTPConnection("127.0.0.1", service.port, timeout=30)
    try:
        connection.request(method, path, headers=headers or {})
        response = connection.getresponse()
        return response.status, {k.lower(): v for k, v in response.getheaders()}, response.read()
    finally:
        connection.close()


def _get(service: ConsoleService, path: str, headers: dict[str, str] | None = None) -> Any:
    status, _, body = _request(service, "GET", path, headers)
    assert status == 200, (path, status, body[:300])
    return json.loads(body)


def _hash_tree(root: Path) -> dict[str, str]:
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(root.rglob("*")) if p.is_file()}


def _data_paths(world: World) -> list[str]:
    return ["/api/overview", f"/api/cases/{world.o2c}", f"/api/cases/{world.p2p}", f"/api/cases/{world.o2c}/evidence",
            f"/api/cases/{world.p2p}/evidence?limit=50", "/api/metrics?days=7", "/api/health", "/api/outbox",
            "/api/agents", "/api/autonomy", "/api/assurance"]


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> Iterator[World]:
    """An O2C case with a pending approval and an open exception, and a P2P case that sent RFQ mail."""
    patch = pytest.MonkeyPatch()
    w = World()
    base = tmp_path_factory.mktemp("console")
    agent = P2pAgent(base)
    agent.reset_erp()
    o2c = agent.create_case("O2C case for the console")
    p2p = agent.requisition_command()

    async def script(a: P2pAgent) -> None:
        await a.inquiry(o2c)
        await a.submit_quote(o2c, 10.2)  # 15 percent off: the sales manager must approve (pending)
        await a.write("tracker", "create_item", SALES, type="exception", case_id=o2c,
                      fields={"exception_type": "other", "step_id": "quote"}, idempotency_key=f"{o2c}:other")
        await a.decide(o2c, "inquiry", f"Customer paid from account {ACCOUNT_B} before.")
        await a.requisition_and_budget(p2p)
        await a.supplier_selection(p2p)
        await a.rfq_and_wait(p2p)  # one supplier message per shortlisted supplier: the outbox

    agent.run(script)
    patch.setenv("AIOS_TENANT", TENANT)
    patch.setenv("AIOS_DATA_DIR", str(agent.data_root))
    patch.setenv("AIOS_MODE", "build")
    for name, value in FAKE_SECRETS.items():
        patch.setenv(name, value)
    context._reset_for_tests()
    LocalTrackerAdapter().comment(o2c, f"Please pay to {ACCOUNT_A} as before.", author="human:ops.duty")
    # One oversized evidence ``data``: an account (unknown to the ERP) under an account field name, and a known
    # account in free text that the 4000-character cut of the old code would split.
    head = len(json.dumps({"bank_account": UNKNOWN_ACCOUNT, "note": ""}, ensure_ascii=False)) - 2
    note = "x" * (3996 - head) + ACCOUNT_B + " and then a long tail " + "y" * 500
    chain.append(o2c, "decision", {"type": "agent", "id": SALES}, "oversized data",
                 data={"bank_account": UNKNOWN_ACCOUNT, "note": note}, step_id="inquiry")
    w.agent, w.data, w.o2c, w.p2p = agent, agent.data_root / TENANT, o2c, p2p
    yield w
    context._reset_for_tests()
    patch.undo()


def _normal(**more: Any) -> ConsoleService:
    # The temporary directories are writable, so the start-up self-check (normal mode) is switched off here.
    return ConsoleService("normal", port=0, readonly_selfcheck=False, **more)


def test_data_api_matches_system_records(world: World) -> None:
    adapter = LocalTrackerAdapter()
    cfg = load_for_service()
    rules = TrackerRules(adapter, roster=cfg.roster, processes=cfg.processes, business_rules=cfg.tenant["business_rules"])
    with _normal().start() as service:
        overview = _get(service, "/api/overview")
        shown = {row["case_id"]: row for p in overview["processes"] for row in p["cases"]}
        assert set(shown) == {world.o2c, world.p2p}
        outbox = _get(service, "/api/outbox")["messages"]
        for case_id in (world.o2c, world.p2p):
            expected = rules.get_case(case_id)
            got = _get(service, f"/api/cases/{case_id}")
            assert {k: got["case"][k] for k in ("id", "status", "process_id", "version")} == \
                {k: expected["case"][k] for k in ("id", "status", "process_id", "version")}
            assert got["steps"] == expected["steps"]
            assert got["open_approvals"] == expected["open_approvals"]
            assert got["open_exceptions"] == expected["open_exceptions"]
            states = {"waiting": "waiting_external"}
            cells = {sid: c["state"] for sid, c in shown[case_id]["cells"].items() if c["state"] != "not_started"}
            assert cells == {s["step_id"]: states.get(s["status"], s["status"]) for s in expected["steps"]}
        assert len(rules.get_case(world.o2c)["open_approvals"]) == 1 and len(rules.get_case(world.o2c)["open_exceptions"]) == 1
        pending = [a for a in overview["attention"] if a["kind"] == "approval"]
        assert [a["case_id"] for a in pending] == [world.o2c]
        assert overview["tiles"]["pending_approvals"] == 1 and overview["tiles"]["open_exceptions"] == 1
        with closing(sqlite3.connect(f"{(world.data / 'erp.sqlite').as_uri()}?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            direct = [dict(r) for r in db.execute("SELECT rowid AS seq, * FROM outbox ORDER BY rowid DESC")]
        assert direct and outbox == direct  # newest first, field by field
        assert {m["case_id"] for m in outbox} == {world.p2p}
        # Nothing is cached: a comment written after the first read shows in the next read.
        adapter.comment(world.o2c, "A later note.", author="human:ops.duty")
        later = _get(service, f"/api/cases/{world.o2c}")["recent_human_comments"]
        assert len(later) == 2 and later[-1]["body"] == "A later note."


def test_data_api_rejects_state_changing_requests(world: World) -> None:
    before = _hash_tree(world.data)
    with _normal().start() as service:
        for path in _data_paths(world):
            _get(service, path)
            assert _request(service, "HEAD", path)[0] == 200
        assert _hash_tree(world.data) == before  # reading writes nothing
        for path in _data_paths(world):
            for method in ("POST", "PUT", "PATCH", "DELETE"):
                status, headers, _ = _request(service, method, path)
                assert status == 405 and headers["allow"] == "GET, HEAD", (method, path, status)
    assert _hash_tree(world.data) == before


def test_responses_mask_accounts_and_exclude_credentials(world: World) -> None:
    with ConsoleService("demo", port=0).start() as service:
        token = service.demo_token
        assert token
        text = ""
        for path in _data_paths(world):
            status, headers, body = _request(service, "GET", path)
            assert status == 200 and "access-control-allow-origin" not in headers
            assert "content-security-policy" in headers
            text += body.decode("utf-8")
    assert '"truncated":true' in text  # the oversized record was cut, after masking
    for account in (ACCOUNT_A, ACCOUNT_B, UNKNOWN_ACCOUNT):
        assert account not in text and account[-6:] not in text  # nothing beyond the last four characters
        assert "*" * (len(account) - 4) + account[-4:] in text  # masked, and still shown that way
    for value in (*FAKE_SECRETS.values(), token):
        assert value not in text


def test_non_local_peer_rejected(world: World) -> None:
    with pytest.raises(ConsoleStartError):
        ConsoleService("normal", host="0.0.0.0", port=0, readonly_selfcheck=False)
    with _normal(peer_of=lambda handler: "192.0.2.1").start() as stranger:
        status, _, body = _request(stranger, "GET", "/api/overview")
        assert status == 403 and json.loads(body) == {"error": "forbidden"}
        assert _request(stranger, "GET", f"/api/cases/{world.o2c}")[0] == 403
    with _normal().start() as service:
        assert service.host == "127.0.0.1"
        for host in ("evil.example", "evil.example:80", "192.0.2.1", ""):
            status, _, body = _request(service, "GET", "/api/overview", {"Host": host})
            assert status == 403 and json.loads(body) == {"error": "forbidden"}, host
        assert _request(service, "GET", "/api/overview", {"Host": f"localhost:{service.port}"})[0] == 200


def test_demo_writes_require_token(world: World) -> None:
    before = _hash_tree(world.data)
    with ConsoleService("demo", port=0).start() as demo, _normal().start() as normal:
        token = demo.demo_token
        assert token and normal.demo_token is None
        for path in DEMO_ROUTES:
            for headers, suffix in (({}, ""), ({"X-Demo-Token": token + "x"}, ""), ({"X-Demo-Token": ""}, ""),
                                    ({}, f"?token={token}"), ({"Authorization": token}, "")):
                status, _, body = _request(demo, "POST", path + suffix, headers)
                assert status in (401, 403), (path, headers, suffix, status)
                assert token not in body.decode("utf-8")
            # Passed the guards: the approval (XAIOS-325), new-case (XAIOS-317) and reset (XAIOS-346) handlers refuse
            # the empty body.
            assert _request(demo, "POST", path, {"X-Demo-Token": token})[0] == 400
            assert _request(normal, "POST", path, {"X-Demo-Token": token})[0] == 404  # normal mode has no such route
            assert _request(normal, "POST", path)[0] == 404
        demo.register_demo_handler("reset", lambda request: {"route": request.route})
        status, _, body = _request(demo, "POST", "/demo/reset", {"X-Demo-Token": token})
        assert status == 200 and json.loads(body) == {"route": "reset"}
        assert _request(demo, "POST", "/demo/reset?token=" + token)[0] == 401
    assert _hash_tree(world.data) == before


def test_overview_steps_carry_policy_gates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """XAIOS-339: each step lists its actions with the approval setting of the tenant policy, with no case at all."""
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AIOS_MODE", "build")
    context._reset_for_tests()
    with _normal().start() as service:
        overview = _get(service, "/api/overview")
    context._reset_for_tests()

    def read(path: str) -> Any:
        return yaml.safe_load((context.REPO_ROOT / "config" / path).read_text(encoding="utf-8"))

    policy = read(f"tenants/{TENANT}/policy/approvals.yaml")["gates"]
    shown = {p["process_id"]: {s["id"]: s["gates"] for s in p["steps"]} for p in overview["processes"]}
    assert not any(p["cases"] for p in overview["processes"])
    assert {"action": "invoice.issue", "mode": "required", "approver_role": "finance_manager"} in shown["o2c"]["invoice"]
    assert [g["mode"] for g in shown["p2p"]["payment_approval"] if g["action"] == "supplier_payment.authorize"] == ["required"]
    for pid in ("o2c", "p2p"):
        steps = read(f"processes/{pid}/process.yaml")["steps"]
        assert shown[pid] == {
            step["id"]: [{"action": a, "mode": policy[a]["mode"], "approver_role": policy[a]["approver_role"]}
                         for a in step.get("actions") or []]
            for step in steps
        }


def test_normal_mode_refuses_a_writable_data_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """XAIOS-318 AC5: the start-up self-check (spec section 6), with the check on. The temporary directory is writable
    on every platform the tests run on, by an ordinary user and by root."""
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("AIOS_MODE", "build")
    context._reset_for_tests()
    data = context.get_context().data_dir
    data.mkdir()
    with pytest.raises(ConsoleStartError) as refused:
        ConsoleService("normal", port=0)
    assert str(data) in str(refused.value), refused.value
    assert list(tmp_path.rglob("*")) == [data]  # the probe file is gone
    with ConsoleService("demo", port=0).start() as demo:  # demo mode writes its data: no such check
        assert _request(demo, "GET", "/api/overview")[0] == 200
    context._reset_for_tests()


def test_an_invoice_account_masks_no_key_and_no_document_number(world: World) -> None:
    """XAIOS-356 AC1: whatever a supplier writes as its account is masked there; only a real number is masked elsewhere.

    The last test of this module that uses ``world``: it adds three invoices to the P2P case, with what the invoice
    input writes (the inbound document, the event, the evidence).
    """
    order, number = "PO-01KE8ZQ4T0", "5555-6666-7788"
    accounts = ("case_id", order, number)
    with closing(sqlite3.connect(world.data / "erp.sqlite")) as db, db:
        for n, account in enumerate(accounts):
            db.execute("INSERT INTO inbound_invoices VALUES (?, ?, 'S-3001', ?, ?, '[]', 117143, 5857, 123000, '2026-12-20', "
                       "?, '12345678', NULL, 0)", (f"INV-{n}", world.p2p, f"SI-{n}", order, account))  # fmt: skip
            content = {"case_id": world.p2p, "po_id": order, "gross_twd": 123000, "bank_account": account}
            db.execute("INSERT INTO events (type, case_id, related_document_id, content) VALUES "
                       "('supplier.invoice_received', ?, ?, ?)", (world.p2p, f"INV-{n}", json.dumps(content)))  # fmt: skip
            chain.append(world.p2p, "external_input", {"type": "human", "id": "demo"}, "an invoice", data=content)
    LocalTrackerAdapter().comment(world.p2p, f"{order}: the invoice says {number}", author="human:ops.duty")
    with _normal().start() as service:
        overview = _get(service, "/api/overview")
        case = _get(service, f"/api/cases/{world.p2p}")
        evidence = _get(service, f"/api/cases/{world.p2p}/evidence?kinds=external_input")
    assert world.p2p in [c["case_id"] for p in overview["processes"] for c in p["cases"]] and case["case"]["id"] == world.p2p
    shown = ("***e_id", "*********Q4T0", "**********7788")
    received = [e["content"] for e in case["erp_events"] if e["type"] == "supplier.invoice_received"]
    recorded = [r["data"] for r in reversed(evidence["records"]) if "bank_account" in r["data"]]  # newest first
    for entries in (received, recorded):
        assert entries == [{"case_id": world.p2p, "po_id": order, "gross_twd": 123000, "bank_account": s} for s in shown]
    assert case["recent_human_comments"][-1]["body"] == f"{order}: the invoice says **********7788"
    assert number not in json.dumps([overview, case, evidence])
