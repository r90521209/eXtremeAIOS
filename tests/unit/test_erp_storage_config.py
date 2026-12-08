"""XAIOS-48: storage locations come from the adapter config; the spec states the migration rule."""

from __future__ import annotations

import shutil
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path

import pytest
import yaml
from aios.adapters.erp.mock import db
from aios.common import context
from aios.tools import demo

REPO = Path(__file__).resolve().parents[2]
TENANT = "demo-tw-mfg"
TENANT_DIR = Path("config") / "tenants" / TENANT


@pytest.fixture
def fake_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """A temporary repository root holding a copy of the tenant config, and an empty data root."""
    root = tmp_path / "repo"
    shutil.copytree(REPO / TENANT_DIR, root / TENANT_DIR)
    monkeypatch.setattr(db, "REPO_ROOT", root)
    monkeypatch.setenv("AIOS_TENANT", TENANT)
    monkeypatch.setenv("AIOS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("AIOS_MODE", raising=False)
    context._reset_for_tests()
    yield root
    context._reset_for_tests()


def _set_storage(root: Path, **storage: str) -> None:
    adapter = root / TENANT_DIR / "adapters" / "erp.mock.yaml"
    config = yaml.safe_load(adapter.read_text(encoding="utf-8"))
    config["storage"].update(storage)
    adapter.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8", newline="")


def test_database_and_seed_locations_follow_the_adapter_config(fake_repo: Path, tmp_path: Path):
    original = fake_repo / TENANT_DIR / "master-data" / "seed.yaml"
    seed = yaml.safe_load(original.read_text(encoding="utf-8"))
    seed["inventory"][0]["on_hand"] = 12345
    original.with_name("other-seed.yaml").write_text(
        yaml.safe_dump(seed, allow_unicode=True), encoding="utf-8", newline=""
    )
    _set_storage(
        fake_repo,
        path="var/{tenant_id}/sub/other.sqlite",
        seed="config/tenants/{tenant_id}/master-data/other-seed.yaml",
    )

    assert demo.main(["reset"]) == 0
    assert (tmp_path / "data" / TENANT / "sub" / "other.sqlite").is_file()
    assert not (tmp_path / "data" / TENANT / "erp.sqlite").exists()
    with closing(db.connect_readonly()) as connection:
        query = "SELECT on_hand FROM inventory WHERE product_id = 'P-CN-0401'"
        assert connection.execute(query).fetchone() == (12345,)


@pytest.mark.parametrize(
    "path",
    [
        "var/other-tenant/erp.sqlite",
        "var/{tenant_id}/../other-tenant/erp.sqlite",
        "elsewhere/{tenant_id}/erp.sqlite",
        "var/{tenant_id}",
    ],
)
def test_storage_path_outside_the_tenant_directory_is_refused(
    fake_repo: Path, tmp_path: Path, path: str
):
    _set_storage(fake_repo, path=path)
    assert demo.main(["reset"]) == 4
    assert not (tmp_path / "data").exists()


def test_spec_states_migration_rule_and_lists_the_seed_columns():
    spec = (REPO / "docs" / "specs" / "mock-erp.md").read_text(encoding="utf-8")
    section = spec.split("## 1. ", 1)[1].split("### ", 1)[0]
    assert "ERP 沒有遷移機制：後續切片新增資料表時，以 `demo reset` 重建作為遷移。" in section
    rows = {line.split("|")[1].strip(): line for line in section.splitlines() if line.startswith("| `")}
    assert "`ar_open_twd`" in rows["`customers`"]
    assert "`ar_overdue_twd`" in rows["`customers`"]
    assert "`currency`" in rows["`price_breaks`"]
    assert "`reserved`" in rows["`inventory`"]
