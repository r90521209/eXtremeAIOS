"""Masking and credential exclusion for every response (spec section 6).

- A bank account is shown with its last four characters only (fewer than five characters: all masked). Fields
  named ``bank_account``, ``*_bank_account``, ``payee_account`` and ``account_number`` are masked by name; any
  string anywhere that contains a full account number of the ERP master data or the seed (decision 7: matched
  against the known accounts, not by digit length) has it replaced by the masked form.
- A note a supplier wrote on a quote or an invoice may name an account that no account field holds (XAIOS-355), so
  for this text alone a digit rule applies: every run of nine or more digits (hyphens or spaces between them, ISO
  dates apart) is masked in every ``note``, and where another string repeats one of the first notes' runs.
  Over-masking a phone number is accepted.
- The account on a supplier's invoice is the supplier's free text too (XAIOS-356): the field is masked by name, but
  only its first such digit run is looked for elsewhere. Otherwise an invoice that says ``case_id`` or the number of
  the purchase order as its account would mask that key or number in every response. What the rule does not catch
  (shorter, with letters, other separators, a second number) is sent as it is where other text repeats it.
- Accounts are replaced in strings and dictionary keys only, never in the serialized text: outside parties write
  account numbers and notes, and a run such as 100000000 must not turn an amount into invalid JSON.
- No value of an environment variable whose name contains TOKEN, KEY, SECRET, PASSWORD or CREDENTIAL, and no
  demo token, is ever sent; fields named ``token``, ``secret``, ``password``, ``api_key``, ``authorization`` are
  left out.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

import yaml

from aios.common import sqlite_ro

__all__ = ["Redactor", "mask_account"]

ACCOUNT_KEYS = frozenset({"bank_account", "payee_account", "account_number"})
_LEAF_KEYS = frozenset({"account", "account_number"})  # the number inside a ``bank_account: {bank, account}`` mapping
OMITTED_KEYS = frozenset({"token", "secret", "password", "api_key", "authorization"})
CREDENTIAL_WORDS = ("TOKEN", "KEY", "SECRET", "PASSWORD", "CREDENTIAL")
KEEP_LAST = 4
_MIN_SECRET_LENGTH = 6  # shorter values would blank out ordinary words
REDACTED = "[redacted]"
_NOTE_TABLES = ("supplier_quotes", "inbound_invoices")  # their ``note`` is the supplier's free text
_INVOICE_TABLE = "inbound_invoices"  # its ``bank_account`` too; every other account column copies the vendor master
_ISO_DATE = re.compile(r"(?<!\d)(?:19|20)\d\d-\d\d-\d\d(?![-\d])")
_NOTE_ACCOUNT = re.compile(r"(?<!\d)\d(?:[ \u00a0\u3000\-‐-―－]?\d){8,}")
_MAX_NOTE_ACCOUNTS = 100  # looked for outside the notes: a note full of numbers must not slow every response down


def mask_account(value: str, keep: int = KEEP_LAST) -> str:
    """Everything but the last ``keep`` characters becomes ``*``; a value of ``keep`` or fewer is fully masked."""
    if len(value) <= keep:
        return "*" * len(value)
    return "*" * (len(value) - keep) + value[-keep:]


def _mask_note(note: str) -> str:
    """A note with every digit run masked that may be an account; ISO dates stay."""
    parts, last = [], 0
    for kept in _ISO_DATE.finditer(note):
        parts += [_NOTE_ACCOUNT.sub(lambda m: mask_account(m[0]), note[last:kept.start()]), kept[0]]
        last = kept.end()
    return "".join(parts) + _NOTE_ACCOUNT.sub(lambda m: mask_account(m[0]), note[last:])


def _is_account_key(key: str) -> bool:
    lowered = key.lower()
    return lowered in ACCOUNT_KEYS or lowered.endswith("_bank_account")


def _note_accounts(note: str) -> list[str]:
    return _NOTE_ACCOUNT.findall(_ISO_DATE.sub("|", note))


def note_accounts(database: Path | None) -> set[str]:
    """The digit runs in the notes of supplier quotes and invoices, at most ``_MAX_NOTE_ACCOUNTS``."""
    found: set[str] = set()
    if database is None or not database.exists():
        return found
    db = sqlite_ro.connect_readonly(database)
    try:
        for table in _NOTE_TABLES:
            if "note" not in [c[1] for c in db.execute(f'PRAGMA table_info("{table}")')]:
                continue  # an ERP database without this table
            for (note,) in db.execute(f'SELECT note FROM "{table}" WHERE note IS NOT NULL ORDER BY rowid'):
                for account in _note_accounts(str(note)):
                    if len(found) >= _MAX_NOTE_ACCOUNTS:
                        return found
                    found.add(account)
    finally:
        db.close()
    return found


def invoice_accounts(database: Path | None) -> set[str]:
    """The first digit run of the account on each supplier's invoice; an account without one names nothing."""
    if database is None or not database.exists():
        return set()
    db = sqlite_ro.connect_readonly(database)
    try:
        if "bank_account" not in [c[1] for c in db.execute(f'PRAGMA table_info("{_INVOICE_TABLE}")')]:
            return set()  # an ERP database without this table
        rows = db.execute(f'SELECT bank_account FROM "{_INVOICE_TABLE}"').fetchall()
    finally:
        db.close()
    return {run for (account,) in rows for run in _note_accounts(str(account))[:1]}


def known_accounts(database: Path | None, seed: Path | None) -> set[str]:
    """Every full account number in the ERP database (read-only) and the seed file, without those on invoices."""
    found: set[str] = set()
    if database is not None and database.exists():
        db = sqlite_ro.connect_readonly(database)
        try:
            for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall():
                if table == _INVOICE_TABLE:
                    continue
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

    def __init__(self, accounts: Iterable[str], secrets_: Iterable[str], noted: Iterable[str] = ()) -> None:
        # Longest first: a number that contains another one is replaced as a whole.
        self._accounts = sorted(set(accounts), key=len, reverse=True)
        self._secrets = sorted(set(secrets_), key=len, reverse=True)
        # Accounts only a note names: whole digit runs, so that a part of another number never matches.
        runs = "|".join(re.escape(a) for a in sorted(set(noted), key=len, reverse=True))
        self._noted = re.compile(rf"(?<!\d)(?:{runs})(?!\d)") if runs else None

    def clean(self, node: Any, in_account: bool = False) -> Any:
        """A copy of ``node`` with keys omitted or masked and strings scrubbed."""
        if isinstance(node, Mapping):
            out: dict[Any, Any] = {}
            for key, value in node.items():
                if isinstance(key, str) and key.lower() in OMITTED_KEYS:
                    continue
                named = isinstance(key, str) and _is_account_key(key)
                name, key = key, self.scrub(key) if isinstance(key, str) else key
                if name == "note" and isinstance(value, str):
                    value = _mask_note(value)
                if isinstance(value, str) and (named or (in_account and name in _LEAF_KEYS)):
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
        if self._noted is not None:
            text = self._noted.sub(lambda found: mask_account(found[0]), text)
        for secret in self._secrets:
            if secret in text:
                text = text.replace(secret, REDACTED)
        return text

    def dump(self, payload: Any) -> bytes:
        """The response body: cleaned, serialized, and searched once more for credentials as text (escapes)."""
        text = json.dumps(self.clean(payload), ensure_ascii=False, separators=(",", ":"),
                          default=lambda value: self.scrub(str(value)))
        for secret in self._secrets:
            for form in {secret, json.dumps(secret, ensure_ascii=False)[1:-1]}:
                text = text.replace(form, REDACTED)
        return text.encode("utf-8")
