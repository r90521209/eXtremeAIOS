"""Run context: tenant, mode, run id, case id and data directory, read from the environment.

The tenant comes only from ``AIOS_TENANT`` (services-overview section 3, rule 1). The
context is read once per process by :func:`get_context` and never changes afterwards;
there is no function or parameter that sets or overrides the tenant.

Environment variables:

- ``AIOS_TENANT`` (required): ``^[a-z0-9][a-z0-9-]{0,62}$``.
- ``AIOS_MODE``: exactly ``build``, ``runtime`` or ``assurance`` (case-sensitive);
  unset means ``build``. Any other value, including ``""``, is a startup failure, never
  a silent fallback to ``build``.
- ``AIOS_RUN_ID`` (default ``adhoc``) and ``AIOS_CASE_ID`` (default ``_platform``):
  ``^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$``. These values become parts of file paths, so
  the formats exclude path traversal.
- ``AIOS_DATA_DIR``: absolute path of the data root; unset means ``<repo>/var``
  (``config/platform.yaml`` ``tenancy.data_dir``). The tenant directory is always
  ``<data root>/<tenant>``.

Loading the context never creates files or directories.

Public API: ``Context``, ``ContextError``, ``load_context(environ)``, ``get_context()``,
and the constants ``MODES``, ``DEFAULT_MODE``, ``TENANT_ENV_VAR``, ``DATA_ROOT_NAME``,
``REPO_ROOT``. Tests call the private ``_reset_for_tests()`` to drop the cached context.
"""

from __future__ import annotations

import os
import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

__all__ = [
    "DATA_ROOT_NAME",
    "DEFAULT_MODE",
    "MODES",
    "REPO_ROOT",
    "TENANT_ENV_VAR",
    "Context",
    "ContextError",
    "get_context",
    "load_context",
]

REPO_ROOT = Path(__file__).resolve().parents[3]
TENANT_ENV_VAR = "AIOS_TENANT"
MODE_ENV_VAR = "AIOS_MODE"
RUN_ID_ENV_VAR = "AIOS_RUN_ID"
CASE_ID_ENV_VAR = "AIOS_CASE_ID"
DATA_DIR_ENV_VAR = "AIOS_DATA_DIR"

MODES = ("build", "runtime", "assurance")
DEFAULT_MODE = "build"
DATA_ROOT_NAME = "var"
DEFAULT_RUN_ID = "adhoc"
DEFAULT_CASE_ID = "_platform"

_TENANT_PATTERN = r"^[a-z0-9][a-z0-9-]{0,62}$"
_ID_PATTERN = r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$"
_TENANT_RE = re.compile(_TENANT_PATTERN)
_ID_RE = re.compile(_ID_PATTERN)


class ContextError(Exception):
    """The environment does not describe a valid run context; the process must not start."""


@dataclass(frozen=True, slots=True)
class Context:
    tenant: str
    mode: str
    run_id: str
    case_id: str
    data_dir: Path


def _check_format(name: str, value: str | None, pattern: re.Pattern[str], text: str) -> str:
    if value is None or pattern.fullmatch(value) is None:
        shown = f"{value!r} (not set)" if value is None else repr(value)
        raise ContextError(f"{name} is invalid: got {shown}; allowed format: {text}")
    return value


def _load_mode(environ: Mapping[str, str]) -> str:
    if MODE_ENV_VAR not in environ:
        return DEFAULT_MODE
    value = environ[MODE_ENV_VAR]
    if value not in MODES:
        allowed = ", ".join(MODES)
        raise ContextError(
            f"{MODE_ENV_VAR} is invalid: got {value!r}; allowed values: {allowed} "
            f"(exact match, case-sensitive / 區分大小寫, no surrounding whitespace)"
        )
    return value


def _load_data_dir(environ: Mapping[str, str], tenant: str) -> Path:
    if DATA_DIR_ENV_VAR not in environ:
        return REPO_ROOT / DATA_ROOT_NAME / tenant
    value = environ[DATA_DIR_ENV_VAR]
    if not value or not Path(value).is_absolute():
        raise ContextError(
            f"{DATA_DIR_ENV_VAR} is invalid: got {value!r}; allowed format: an absolute path "
            f"(the data root; the tenant directory is <root>/<tenant>)"
        )
    return Path(value) / tenant


def load_context(environ: Mapping[str, str] | None = None) -> Context:
    """Build a Context from ``environ`` (default ``os.environ``); raise ContextError if invalid."""
    env = os.environ if environ is None else environ
    tenant = _check_format(TENANT_ENV_VAR, env.get(TENANT_ENV_VAR), _TENANT_RE, _TENANT_PATTERN)
    mode = _load_mode(env)
    run_id = _check_format(RUN_ID_ENV_VAR, env.get(RUN_ID_ENV_VAR, DEFAULT_RUN_ID), _ID_RE, _ID_PATTERN)
    case_id = _check_format(CASE_ID_ENV_VAR, env.get(CASE_ID_ENV_VAR, DEFAULT_CASE_ID), _ID_RE, _ID_PATTERN)
    data_dir = _load_data_dir(env, tenant)
    return Context(tenant=tenant, mode=mode, run_id=run_id, case_id=case_id, data_dir=data_dir)


_lock = threading.Lock()
_cached: Context | None = None


def get_context() -> Context:
    """Return the process's context, read from ``os.environ`` on the first call only."""
    global _cached
    with _lock:
        if _cached is None:
            _cached = load_context(os.environ)
        return _cached


def _reset_for_tests() -> None:
    """Drop the cached context. For tests only; services never call this."""
    global _cached
    with _lock:
        _cached = None
