"""Masking and credential exclusion for every response (spec section 6).

- A bank account is shown with its last four characters only (fewer than five characters: all masked). Fields
  named ``bank_account``, ``*_bank_account``, ``payee_account`` and ``account_number`` are masked by name; any
  string anywhere that contains a full account number of the ERP master data or the seed (decision 7: matched
  against the known accounts, not by digit length) has it replaced by the masked form.
- No value of an environment variable whose name contains TOKEN, KEY, SECRET, PASSWORD or CREDENTIAL, and no
  demo token, is ever sent; fields named ``token``, ``secret``, ``password``, ``api_key``, ``authorization`` are
  left out.
"""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

import yaml

from aios.adapters.erp.mock.db import BUSY_TIMEOUT_SECONDS

__all__ = ["Redactor", "mask_account"]

ACCOUNT_KEYS = frozenset({"bank_account", "payee_account", "account_number"})
_LEAF_KEYS = frozenset({"account", "account_number"})  # the number inside a ``bank_account: {bank, account}`` mapping
OMITTED_KEYS = frozenset({"token", "secret", "password", "api_key", "authorization"})
CREDENTIAL_WORDS = ("TOKEN", "KEY", "SECRET", "PASSWORD", "CREDENTIAL")
KEEP_LAST = 4
_MIN_SECRET_LENGTH = 6  # shorter values would blank out ordinary words
REDACTED = "[redacted]"


def mask_account(value: str, keep: int = KEEP_LAST) -> str:
    """Everything but the last ``keep`` characters becomes ``*``; a value of ``keep`` or fewer is fully masked."""
    if len(value) <= keep:
        return "*" * len(value)
    return "*" * (len(value) - keep) + value[-keep:]


def _is_account_key(key: str) -> bool:
    lowered = key.lower()
    return lowered in ACCOUNT_KEYS or lowered.endswith("_bank_account")


def known_accounts(database: Path | None, seed: Path | None) -> set[str]:
    """Every full account number in the ERP database (read-only) and the seed file."""
    found: set[str] = set()
    if database is not None and database.exists():
        db = sqlite3.connect(f"{database.resolve().as_uri()}?mode=ro", uri=True, timeout=BUSY_TIMEOUT_SECONDS)
        try:
            for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
                columns = [c[1] for c in db.execute(f'PRAGMA table_info("{table}")') if _is_account_key(c[1])]
                for column in columns:
                    rows = db.execute(f'SELECT "{column}" FROM "{table}"').fetchall()
                    found.update(row[0] for row in rows if isinstance(row[0], str) and row[0])
        finally:
            db.close()
    if seed is not None and seed.exists():
        _collect(yaml.safe_load(seed.read_text(encoding="utf-8")), found, False)
    return {a for a in found if len(a) > KEEP_LAST}


def _collect(node: Any, found: set[str], inside: bool) -> None:
    if isinstance(node, Mapping):
        for key, value in node.items():
            named = isinstance(key, str) and _is_account_key(key)
            if isinstance(value, str) and (named or (inside and key in _LEAF_KEYS)):
                found.add(value)
            else:
                _collect(value, found, inside or named)
    elif isinstance(node, list):
        for item in node:
            _collect(item, found, inside)


def secret_values(extra: Iterable[str] = ()) -> set[str]:
    """Values of credential-looking environment variables, and ``extra`` (the demo token)."""
    values = {v for k, v in os.environ.items() if any(w in k.upper() for w in CREDENTIAL_WORDS)}
    values.update(extra)
    return {v for v in values if len(v) >= _MIN_SECRET_LENGTH}


class Redactor:
    """Built per request, so accounts and environment values are current."""

    def __init__(self, accounts: Iterable[str], secrets_: Iterable[str]) -> None:
        # Longest first: a number that contains another one is replaced as a whole.
        self._accounts = sorted(set(accounts), key=len, reverse=True)
        self._secrets = sorted(set(secrets_), key=len, reverse=True)

    def clean(self, node: Any, in_account: bool = False) -> Any:
        """A copy of ``node`` with keys omitted or masked and strings scrubbed."""
        if isinstance(node, Mapping):
            out: dict[Any, Any] = {}
            for key, value in node.items():
                if isinstance(key, str) and key.lower() in OMITTED_KEYS:
                    continue
                named = isinstance(key, str) and _is_account_key(key)
                if isinstance(value, str) and (named or (in_account and key in _LEAF_KEYS)):
                    out[key] = mask_account(value)
                elif named and isinstance(value, (int, float)) and not isinstance(value, bool):
                    out[key] = mask_account(str(value))
                else:
                    out[key] = self.clean(value, in_account or named)
            return out
        if isinstance(node, (list, tuple)):
            return [self.clean(item, in_account) for item in node]
        if isinstance(node, str):
            return self.scrub(node)
        return node

    def scrub(self, text: str) -> str:
        for account in self._accounts:
            if account in text:
                text = text.replace(account, mask_account(account))
        for secret in self._secrets:
            if secret in text:
                text = text.replace(secret, REDACTED)
        return text

    def dump(self, payload: Any) -> bytes:
        """The response body: cleaned, serialized, and scrubbed once more as text (dictionary keys, escapes)."""
        text = json.dumps(self.clean(payload), ensure_ascii=False, separators=(",", ":"), default=str)
        for secret in self._secrets:
            for form in {secret, json.dumps(secret, ensure_ascii=False)[1:-1]}:
                text = text.replace(form, REDACTED)
        for account in self._accounts:
            text = text.replace(account, mask_account(account))
        return text.encode("utf-8")
