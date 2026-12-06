"""The coverage threshold is the same in pyproject.toml and project-profile.yaml."""

import tomllib
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[2]
EXPECTED_THRESHOLD = 70


def test_pyproject_coverage_threshold():
    text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    data = tomllib.loads(text)
    assert data["tool"]["coverage"]["report"]["fail_under"] == EXPECTED_THRESHOLD


def test_project_profile_coverage_threshold():
    text = (REPO_ROOT / "project-profile.yaml").read_text(encoding="utf-8")
    data = yaml.safe_load(text)
    assert data["quality"]["coverage_threshold"] == EXPECTED_THRESHOLD


def test_pytest_pythonpath_is_services():
    text = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    data = tomllib.loads(text)
    assert data["tool"]["pytest"]["ini_options"]["pythonpath"] == ["services"]
