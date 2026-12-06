"""The services/aios package skeleton matches docs/specs/services-overview.md section 2."""

import importlib
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]

SUBPACKAGES = [
    "common",
    "evidence",
    "adapters",
    "adapters.tracker",
    "adapters.erp",
    "adapters.erp.mock",
    "tracker",
    "gateway",
    "gateway.actions",
    "servers",
    "dispatcher",
    "assurance",
    "tools",
]

MODULES = ["aios"] + [f"aios.{name}" for name in SUBPACKAGES]


@pytest.mark.parametrize("module_name", MODULES)
def test_subpackage_imports(module_name):
    module = importlib.import_module(module_name)
    init_file = Path(module.__file__).resolve()
    expected = REPO_ROOT / "services" / Path(*module_name.split(".")) / "__init__.py"
    assert init_file == expected.resolve()


def test_test_directories_exist():
    assert (REPO_ROOT / "tests" / "unit").is_dir()
    assert (REPO_ROOT / "tests" / "contract").is_dir()
