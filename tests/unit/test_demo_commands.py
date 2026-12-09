"""XAIOS-79: demo commands new-case, advance, customer-input accept-quote and show (docs/specs/mock-erp.md section 7)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from typing import Any

import pytest
from aios.adapters.erp.mock import customer_input as ci
from aios.adapters.erp.mock import db, sim_clock
from aios.common import context
from aios.evidence import chain
from aios.tools import demo

TENANT = "demo-tw-mfg"
CASE = "CASE-0001"
LINES = json.dumps([{"product_id": "P-CN-0401", "qty": 100}])


@pytest.fixture
def erp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    assert demo.main(["reset"]) == 0
    yield tmp_path
    context._reset_for_tests()


def _quote(quotation_id: str, case_id: str = CASE, status: str = "issued") -> None:
    with closing(db.connect_readwrite()) as con, con:
        con.execute(
            "INSERT INTO quotations VALUES (?, ?, 'C-1001', ?, 'NET30', '2026-12-31', ?)",
            (quotation_id, case_id, LINES, status),
        )


def _status(quotation_id: str) -> str:
    with closing(db.connect_readonly()) as con:
        return str(
            con.execute(
                "SELECT status FROM quotations WHERE id = ?", (quotation_id,)
            ).fetchone()[0]
        )


def _events() -> list[tuple[Any, ...]]:
    with closing(db.connect_readonly()) as con:
        return con.execute("SELECT * FROM events ORDER BY seq").fetchall()


def _state() -> tuple[Any, ...]:
    """Everything a write could change: events, quotations, idempotency and every evidence chain."""
    with closing(db.connect_readonly()) as con:
        rows = [
            con.execute(f"SELECT * FROM {t}").fetchall()
            for t in ("events", "quotations", "idempotency")
        ]
    directory = context.get_context().data_dir / "evidence"
    chains = (
        {p.name: p.read_bytes() for p in directory.glob("*.jsonl")}
        if directory.is_dir()
        else {}
    )
    return (rows, chains)


def _accept(*extra: str, case: str = CASE, operator: str | None = "Amy") -> int:
    args = ["customer-input", "accept-quote", "--case", case]
    if operator is not None:
        args += ["--operator", operator]
    return demo.main([*args, *extra])


def _new_case(erp: Path) -> str:
    assert (
        demo.main(
            [
                "new-case",
                "--customer",
                "C-1001",
                "--text",
                "quote 100 pcs",
                "--transaction-id",
                "N-1",
            ]
        )
        == 0
    )
    return CASE


def test_accept_quote_records_event_and_evidence(
    erp: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    case = _new_case(erp)
    _quote("Q-1")
    before = len(chain.read(case, kinds=["external_input"]))
    assert _accept() == 0
    event = [e for e in _events() if e[1] == "customer.accepted_quote"]
    assert len(event) == 1
    source = json.loads(event[0][7])
    assert source["type"] == "demo_operator"
    assert source["entered_by"] == "Amy"
    assert _status("Q-1") == "accepted"
    assert (
        len(chain.read(case, kinds=["external_input"])) == before + 1
    )  # deliberate break (b): bypassing fails here
    assert chain.verify(case).ok


def test_missing_operator_is_a_usage_error_and_writes_nothing(erp: Path) -> None:
    _new_case(erp)
    _quote("Q-1")
    before = _state()
    with pytest.raises(SystemExit) as exc:
        _accept(operator=None)
    assert exc.value.code == 2
    assert _state() == before


def test_no_issued_quotation(erp: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _new_case(erp)
    _quote("Q-1", status="cancelled")
    before = _state()
    capsys.readouterr()
    assert _accept() == 1
    err = capsys.readouterr().err
    assert len(err.strip().splitlines()) == 1
    assert _state() == before


def test_several_issued_quotations_without_quotation_lists_them(
    erp: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _new_case(erp)
    _quote("Q-1")
    _quote("Q-2")
    before = _state()
    capsys.readouterr()
    assert (
        _accept() == 1
    )  # deliberate break (c): removing the multi-quotation check fails here
    err = capsys.readouterr().err
    assert "Q-1" in err
    assert "Q-2" in err
    assert _state() == before


def test_several_issued_quotations_with_quotation_accepts_only_that_one(
    erp: Path,
) -> None:
    _new_case(erp)
    _quote("Q-1")
    _quote("Q-2")
    assert _accept("--quotation", "Q-2") == 0
    assert _status("Q-2") == "accepted"
    assert _status("Q-1") == "issued"


@pytest.mark.parametrize("target", ["other-case", "not-issued", "unknown"])
def test_quotation_of_another_case_or_not_issued_is_refused(
    erp: Path, target: str
) -> None:
    _new_case(erp)
    _quote("Q-1")
    _quote("Q-OTHER", case_id="CASE-0099")
    _quote("Q-DONE", status="accepted")
    chosen = {"other-case": "Q-OTHER", "not-issued": "Q-DONE", "unknown": "Q-404"}[
        target
    ]
    before = _state()
    assert _accept("--quotation", chosen) == 1
    assert _state() == before


def test_same_transaction_id_twice_writes_once(erp: Path) -> None:
    case = _new_case(erp)
    _quote("Q-1")
    assert _accept("--transaction-id", "TX-1") == 0
    after_first = _state()
    count = len(chain.read(case, kinds=["external_input"]))
    assert _accept("--transaction-id", "TX-1") == 0
    assert _state() == after_first
    assert len(chain.read(case, kinds=["external_input"])) == count


def test_transaction_id_reused_across_cases_is_refused_and_writes_nothing(
    erp: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _new_case(erp)
    _quote("Q-1")
    _quote("Q-2", case_id="CASE-0002")
    assert _accept("--transaction-id", "TX-1") == 0
    before = _state()
    capsys.readouterr()
    assert _accept("--transaction-id", "TX-1", case="CASE-0002") == 1
    captured = capsys.readouterr()
    assert len(captured.err.strip().splitlines()) == 1
    assert "CASE-0001" in captured.err
    assert _state() == before
    assert _status("Q-2") == "issued"


def test_transaction_id_first_used_by_new_case_follows_the_normal_checks(
    erp: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _new_case(erp)  # transaction id N-1
    assert _accept("--transaction-id", "N-1") == 1  # no issued quotation
    assert "no issued quotation" in capsys.readouterr().err
    _quote("Q-1")
    assert (
        _accept("--transaction-id", "N-1") == 1
    )  # same id, other content: refused by the tool
    assert _status("Q-1") == "issued"


def test_damaged_idempotency_record_fails_in_one_line(
    erp: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _new_case(erp)
    _quote("Q-1")
    with closing(db.connect_readwrite()) as con, con:
        con.execute(
            "INSERT INTO idempotency (key, operation, result) VALUES (?, 'record_customer_input', ?)",
            ("customer_input:BAD", "[1, 2"),
        )
    capsys.readouterr()
    assert _accept("--transaction-id", "BAD") == 1
    err = capsys.readouterr().err
    assert len(err.strip().splitlines()) == 1
    assert "Traceback" not in err
    assert _status("Q-1") == "issued"


def test_accept_quote_writes_only_through_record_customer_input(
    erp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _new_case(erp)
    _quote("Q-1")
    calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    real = ci.record_customer_input

    def spy(
        type: str, fields: dict[str, Any], source: dict[str, Any]
    ) -> dict[str, Any]:
        calls.append((type, fields, source))
        return real(type, fields, source)

    monkeypatch.setattr(demo, "record_customer_input", spy)
    assert _accept() == 0
    assert [(c[0], c[1], c[2]["type"], c[2]["entered_by"]) for c in calls] == [
        ("accept_quote", {"quotation_id": "Q-1"}, "demo_operator", "Amy")
    ]


def test_advance_hours_prints_new_time_and_writes_due_events(
    erp: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    start = sim_clock.ErpClock().now()
    with closing(db.connect_readwrite()) as con, con:
        sim_clock.schedule_event(
            con,
            due_at=start.replace(hour=start.hour + 1),
            type="bank.receipt",
            case_id=CASE,
            source={
                "type": "simulation",
                "entered_by": "test",
                "transaction_id": "S-1",
            },
        )
    capsys.readouterr()
    assert demo.main(["advance", "--hours", "2"]) == 0
    assert "2026-11-16T11:00:00Z" in capsys.readouterr().out
    assert [e[1] for e in _events()] == ["bank.receipt"]


def test_advance_days_and_hours_combine(
    erp: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    assert demo.main(["advance", "--days", "1", "--hours", "2"]) == 0
    assert "2026-11-17T11:00:00Z" in capsys.readouterr().out


@pytest.mark.parametrize(
    "args", [[], ["--days", "-1"], ["--hours", "-2"], ["--days", "0"]]
)
def test_advance_bad_amounts_are_usage_errors(erp: Path, args: list[str]) -> None:
    before = sim_clock.ErpClock().now()
    assert demo.main(["advance", *args]) == 2
    assert sim_clock.ErpClock().now() == before


def test_new_case_records_initial_inquiry(
    erp: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    capsys.readouterr()
    assert (
        demo.main(["new-case", "--customer", "C-1001", "--text", "quote 100 pcs"]) == 0
    )
    assert capsys.readouterr().out.strip() == CASE
    rows = _events()
    assert [(r[1], r[2]) for r in rows] == [("customer.inquiry_received", CASE)]
    assert json.loads(rows[0][7])["type"] == "initial_inquiry"
    assert len(chain.read(CASE, kinds=["external_input"])) == 1


def test_new_case_unknown_customer_writes_nothing(erp: Path) -> None:
    before = _state()
    assert demo.main(["new-case", "--customer", "C-9999", "--text", "hello"]) == 1
    assert _state() == before


def test_show_prints_documents_and_events_and_leaves_the_database_unchanged(
    erp: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _new_case(erp)
    _quote("Q-1")
    assert _accept() == 0
    path = db.database_path()
    snapshot = path.read_bytes()
    capsys.readouterr()
    assert (
        demo.main(["show", CASE]) == 0
    )  # deliberate break (a): a read-write connection that writes fails below
    shown = json.loads(capsys.readouterr().out)
    assert [q["id"] for q in shown["documents"]["quotations"]] == ["Q-1"]
    assert [e["type"] for e in shown["events"]] == [
        "customer.inquiry_received",
        "customer.accepted_quote",
    ]
    assert shown["events"][1]["source"]["entered_by"] == "Amy"
    assert path.read_bytes() == snapshot


def test_show_unknown_case_fails(erp: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert demo.main(["show", "CASE-0042"]) == 1
    assert "CASE-0042" in capsys.readouterr().err


def test_show_uses_a_read_only_connection(
    erp: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _new_case(erp)
    monkeypatch.setattr(
        db,
        "connect_readwrite",
        lambda: pytest.fail("show must not open a read-write connection"),
    )
    assert demo.main(["show", CASE]) == 0
