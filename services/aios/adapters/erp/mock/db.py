"""Mock ERP storage: configured paths and the two kinds of database connection.

The tenant and the data directory come only from the run context; the database and seed
locations come from the ``storage`` block of the tenant's ERP adapter config. No function
here accepts a tenant.

- :func:`connect_readonly` is for the read tools: the database file is opened with
  ``mode=ro`` and no other database can be attached, so SQLite itself rejects every write.
- :func:`connect_readwrite` is only for the ERP write functions (called by the gateway);
  foreign keys are enforced on it.

Neither connection creates a missing database; run ``python -m aios.tools.demo reset``.
The caller closes the connection.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from aios.common.context import DATA_ROOT_NAME, REPO_ROOT, get_context

__all__ = [
    "StorageConfigError",
    "adapter_config",
    "connect_readonly",
    "connect_readwrite",
    "database_path",
    "seed_path",
]

_TENANT_FIELD = "{tenant_id}"


class StorageConfigError(Exception):
    """The ERP adapter's ``storage`` configuration cannot be used."""


def adapter_config() -> dict[str, Any]:
    """The tenant's ERP adapter config (``adapters/erp.mock.yaml``)."""
    tenant_dir = REPO_ROOT / "config" / "tenants" / get_context().tenant
    try:
        tenant = yaml.safe_load((tenant_dir / "tenant.yaml").read_text(encoding="utf-8"))
        adapter = tenant_dir / tenant["adapters"]["erp"]["config"]
        config = yaml.safe_load(adapter.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError, KeyError, TypeError) as exc:
        raise StorageConfigError(f"cannot read the ERP adapter config in {tenant_dir}: {exc!r}") from exc
    if not isinstance(config, dict):
        raise StorageConfigError(f"the ERP adapter config in {tenant_dir} is not a mapping")
    return config


def _storage() -> dict[str, str]:
    try:
        storage = adapter_config()["storage"]
        return {"path": str(storage["path"]), "seed": str(storage["seed"])}
    except (KeyError, TypeError) as exc:
        raise StorageConfigError(f"cannot read the ERP storage config: {exc!r}") from exc


def database_path() -> Path:
    """``storage.path``, with its ``var/{tenant_id}`` prefix mapped to the context's data directory."""
    configured = _storage()["path"]
    parts = PurePosixPath(configured).parts
    if len(parts) < 3 or parts[:2] != (DATA_ROOT_NAME, _TENANT_FIELD) or ".." in parts:
        raise StorageConfigError(
            f"storage.path must be {DATA_ROOT_NAME}/{_TENANT_FIELD}/<file>, got {configured!r}"
        )
    return get_context().data_dir.joinpath(*parts[2:])


def seed_path() -> Path:
    """``storage.seed``, relative to the repository root."""
    return REPO_ROOT / _storage()["seed"].replace(_TENANT_FIELD, get_context().tenant)


def _connect(mode: str, **options: Any) -> sqlite3.Connection:
    uri = f"{database_path().resolve().as_uri()}?mode={mode}"
    return sqlite3.connect(uri, uri=True, **options)


def connect_readonly() -> sqlite3.Connection:
    connection = _connect("ro")
    # mode=ro covers only the opened file: ATTACH reopens it (or any other file) writable,
    # and VACUUM INTO attaches its target. SQL cannot raise this limit again.
    connection.setlimit(sqlite3.SQLITE_LIMIT_ATTACHED, 0)
    return connection


def connect_readwrite() -> sqlite3.Connection:
    # No statement cache: every statement is prepared anew, so an authorizer judges each execution.
    connection = _connect("rw", cached_statements=0)
    connection.execute("PRAGMA foreign_keys = ON")
    return connection
