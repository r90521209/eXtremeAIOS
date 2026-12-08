"""The adapter interface and the behaviour specific to the local adapter (XAIOS-54)."""

from __future__ import annotations

import inspect
import os
import sqlite3
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml
from aios.adapters.tracker.base import (
    COMMON_FIELDS,
    INITIAL_STATUS,
    TYPE_FIELDS,
    Change,
    TrackerAdapter,
)
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common import context
from aios.common.errors import ToolError

REPO = Path(__file__).resolve().parents[2]
TENANT = "demo-tw-mfg"
METHODS = [
    "changes_since",
    "comment",
    "create",
    "get",
    "get_comments",
    "get_facts",
    "item_url",
    "resolve_human",
    "search",
    "set_facts",
    "transition",
    "update",
]


@pytest.fixture
def data_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    yield tmp_path
    context._reset_for_tests()


@pytest.fixture
def adapter(data_root: Path) -> LocalTrackerAdapter:
    return LocalTrackerAdapter()


def _db_rows(data_root: Path, sql: str) -> list[tuple]:
    db = sqlite3.connect(data_root / TENANT / "tracker.sqlite")
    try:
        return db.execute(sql).fetchall()
    finally:
        db.close()


def _snapshot(root: Path) -> dict[str, tuple[int, int]]:
    return {str(p): (p.stat().st_size, p.stat().st_mtime_ns) for p in root.rglob("*")} if root.exists() else {}


# --- the abstract interface ----------------------------------------------------------------
def test_interface_has_exactly_these_methods():
    assert sorted(TrackerAdapter.__abstractmethods__) == METHODS


@pytest.mark.parametrize("missing", METHODS)
def test_subclass_missing_a_method_cannot_be_instantiated(missing):
    body = {name: (lambda self, *a, **k: None) for name in METHODS if name != missing}
    incomplete = type("Incomplete", (TrackerAdapter,), body)
    with pytest.raises(TypeError):
        incomplete()


def test_local_adapter_instantiates_with_the_same_signatures(adapter):
    for name in METHODS:
        ours = inspect.signature(getattr(LocalTrackerAdapter, name))
        base = inspect.signature(getattr(TrackerAdapter, name))
        assert list(ours.parameters) == list(base.parameters), name


def test_model_constants_match_the_contract():
    model = yaml.safe_load((REPO / "contracts" / "tracker.tools.yaml").read_text(encoding="utf-8"))["model"]
    assert list(TYPE_FIELDS) == model["item_types"]
    assert list(COMMON_FIELDS) == model["common_fields"]
    for item_type, fields in TYPE_FIELDS.items():
        assert list(fields) == model[f"{item_type}_fields"]
        assert INITIAL_STATUS[item_type] == model["statuses"][item_type][0]


# --- storage -------------------------------------------------------------------------------
def test_database_lives_under_aios_data_dir_and_var_is_untouched(data_root):
    before = _snapshot(REPO / "var")
    LocalTrackerAdapter().create("case", {"title": "t"}, "k")
    assert (data_root / TENANT / "tracker.sqlite").is_file()
    tables = {name for (name,) in _db_rows(data_root, "SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"items", "comments", "changes"} <= tables
    assert _snapshot(REPO / "var") == before


def test_every_write_adds_one_change_and_one_version(adapter, data_root):
    sql = "SELECT seq, version FROM changes ORDER BY seq"
    case = adapter.create("case", {"title": "t"}, "k").item
    writes = [
        lambda: adapter.update(case["id"], {"title": "u"}, 1),
        lambda: adapter.transition(case["id"], "on_hold", 2),
        lambda: adapter.set_facts(case["id"], {"a": 1}, 3),
    ]
    assert [v for _, v in _db_rows(data_root, sql)] == [1]
    for number, write in enumerate(writes, start=2):
        assert write()["version"] == number
        rows = _db_rows(data_root, sql)
        assert [v for _, v in rows] == list(range(1, number + 1))
        seqs = [s for s, _ in rows]
        assert seqs == sorted(set(seqs))
    cursor = adapter.changes_since(None).cursor
    assert adapter.changes_since(cursor).changes == []
    assert adapter.changes_since(cursor).cursor == cursor


@pytest.mark.parametrize("write", ["create", "update", "transition", "set_facts", "comment"])
def test_a_failed_write_leaves_nothing_behind(adapter, data_root, write):
    case_id = adapter.create("case", {"title": "t"}, "k").item["id"]
    db = sqlite3.connect(data_root / TENANT / "tracker.sqlite")
    db.execute("CREATE TRIGGER no_changes BEFORE INSERT ON changes BEGIN SELECT RAISE(ABORT, 'boom'); END")
    db.commit()
    db.close()
    before = [_db_rows(data_root, f"SELECT * FROM {t}") for t in ("items", "comments", "changes")]
    calls = {
        "create": lambda: adapter.create("case", {}, "k2"),
        "update": lambda: adapter.update(case_id, {"title": "u"}, 1),
        "transition": lambda: adapter.transition(case_id, "on_hold", 1),
        "set_facts": lambda: adapter.set_facts(case_id, {"a": 1}, 1),
        "comment": lambda: adapter.comment(case_id, "hi", author="human:cfo"),
    }
    with pytest.raises(ToolError) as caught:
        calls[write]()
    assert caught.value.code == "INTERNAL_ERROR"
    assert [_db_rows(data_root, f"SELECT * FROM {t}") for t in ("items", "comments", "changes")] == before


def test_state_survives_a_new_instance(adapter):
    case = adapter.create("case", {"title": "t"}, "k").item
    cursor = adapter.changes_since(None).cursor
    adapter.set_facts(case["id"], {"客戶": {"名稱": "測試"}}, 1)
    adapter.comment(case["id"], "第一行\n第二行", author="human:cfo")

    again = LocalTrackerAdapter()
    assert again.get(case["id"]) == adapter.get(case["id"])
    assert again.get_facts(case["id"]) == {"客戶": {"名稱": "測試"}}
    assert again.get_comments(case["id"]) == adapter.get_comments(case["id"])
    repeat = again.create("case", {"title": "other"}, "k")
    assert (repeat.item["id"], repeat.created) == (case["id"], False)
    assert set(again.changes_since(cursor).changes) == {Change(case["id"], case["id"])}


# --- concurrency ---------------------------------------------------------------------------
WORKER = """
import sys, time
from pathlib import Path
from aios.adapters.tracker.local import LocalTrackerAdapter
from aios.common.errors import ToolError

item_id, version, name, sync = sys.argv[1], int(sys.argv[2]), sys.argv[3], Path(sys.argv[4])
adapter = LocalTrackerAdapter()
(sync / name).touch()
deadline = time.monotonic() + 30
while not (sync / "go").exists():
    assert time.monotonic() < deadline
    time.sleep(0.001)
try:
    adapter.update(item_id, {"title": name}, version)
    print("OK")
except ToolError as exc:
    print(exc.code)
"""


def test_two_processes_writing_the_same_version_only_one_wins(adapter, tmp_path):
    item = adapter.create("step", {"title": "t"}, "k").item
    sync = tmp_path / "sync"
    sync.mkdir()
    env = dict(os.environ, PYTHONPATH=str(REPO / "services"))
    workers = [
        subprocess.Popen(
            [sys.executable, "-c", WORKER, item["id"], str(item["version"]), name, str(sync)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        for name in ("w1", "w2")
    ]
    try:
        deadline = time.monotonic() + 30
        while not ((sync / "w1").exists() and (sync / "w2").exists()):
            assert time.monotonic() < deadline, "workers did not start"
            time.sleep(0.01)
        (sync / "go").touch()
        results = [worker.communicate(timeout=60) for worker in workers]
    finally:
        for worker in workers:
            if worker.poll() is None:
                worker.kill()
                worker.wait()
    assert [w.returncode for w in workers] == [0, 0], [err for _, err in results]
    assert sorted(out.decode().strip() for out, _ in results) == ["CONFLICT", "OK"]
    assert adapter.get(item["id"])["version"] == item["version"] + 1


# --- local identities and addresses --------------------------------------------------------
def test_resolve_human_uses_the_tenant_identities(adapter):
    assert adapter.resolve_human("human:fin.mgr") == {"finance_manager"}
    for stranger in ("o2c-sales", "o2c-orchestrator", "human:nobody", "fin.mgr", ""):
        assert adapter.resolve_human(stranger) == frozenset()


def test_item_url_is_none(adapter):
    assert adapter.item_url(adapter.create("case", {}, "k").item["id"]) is None


# --- input outside the model ---------------------------------------------------------------
@pytest.mark.parametrize(
    "call",
    [
        lambda a, c: a.create("ticket", {}, "x"),
        lambda a, c: a.create("step", {"tenant_id": "other"}, "x"),
        lambda a, c: a.create("step", {"version": 7}, "x"),
        lambda a, c: a.create("case", {"case_id": c}, "x"),
        lambda a, c: a.create("case", {}, ""),
        lambda a, c: a.update(c, {"status": "closed"}, 1),
        lambda a, c: a.update(c, {"case_id": "other"}, 1),
        lambda a, c: a.update(c, {"facts": {"n": float("nan")}}, 1),
        lambda a, c: a.update(c, {"title": "u"}, True),
        lambda a, c: a.get("missing"),
        lambda a, c: a.search(status="open"),
        lambda a, c: a.search(updated_since="2026-01-01T00:00:00"),
        lambda a, c: a.changes_since("not-a-cursor"),
        lambda a, c: a.changes_since("9" * 30),
        lambda a, c: a.changes_since("-" + "9" * 30),
        lambda a, c: a.transition(c, "on_hold", 1, {"status": "closed"}),
        lambda a, c: a.transition(c, "on_hold", 1, {"case_id": "other"}),
        lambda a, c: a.transition(c, "on_hold", 1, ["lease"]),
    ],
)
def test_input_outside_the_model_is_refused_and_writes_nothing(adapter, call):
    case_id = adapter.create("case", {"title": "t"}, "k").item["id"]
    cursor = adapter.changes_since(None).cursor
    with pytest.raises(ToolError) as caught:
        call(adapter, case_id)
    assert caught.value.code == "SCHEMA_VIOLATION"
    assert adapter.changes_since(cursor).changes == []
    assert len(adapter.search()) == 1
