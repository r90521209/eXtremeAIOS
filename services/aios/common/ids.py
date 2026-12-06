"""Identifiers: ULIDs and content-derived idempotency keys.

Public API:

- ``new_ulid() -> str``: a 26-character Crockford Base32 ULID. The 48-bit time part is
  the Unix time in milliseconds taken from :func:`aios.common.clock.now`; the 80-bit
  random part comes from :mod:`secrets`. No in-process state is kept, so ULIDs made in
  the same millisecond are unique but not ordered among themselves (spec XAIOS-23).
- ``ulid_timestamp_ms(ulid) -> int``: decodes the time part of a ULID.
- ``canonical_json(value) -> str``: sorted keys, separators ``(",", ":")``,
  ``ensure_ascii=False``, ``allow_nan=False``. Hash it as UTF-8. Values JSON cannot
  represent raise instead of being silently converted: set, datetime, ... raise
  ``TypeError``; NaN, Infinity and -Infinity raise ``ValueError``. Only these
  container types are accepted: ``dict`` with ``str`` keys (any other key type, e.g.
  int, None, float, bool, raises ``TypeError`` naming the key and its path, because
  ``json`` would silently turn it into a string) and ``list``. Tuples are rejected with
  ``TypeError`` rather than silently becoming arrays.
- ``idempotency_key(scope, payload) -> str``: 64 lowercase hex chars,
  ``sha256(canonical_json([scope, payload]).encode("utf-8"))``.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

from aios.common import clock

__all__ = ["CROCKFORD_ALPHABET", "canonical_json", "idempotency_key", "new_ulid", "ulid_timestamp_ms"]

CROCKFORD_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
_DECODE = {char: index for index, char in enumerate(CROCKFORD_ALPHABET)}
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_MAX_TIME_MS = (1 << 48) - 1
_ULID_LENGTH = 26


def _encode(value: int, length: int) -> str:
    chars = []
    for _ in range(length):
        chars.append(CROCKFORD_ALPHABET[value & 0x1F])
        value >>= 5
    return "".join(reversed(chars))


def new_ulid() -> str:
    """Return a new ULID whose time part is ``clock.now()`` in Unix milliseconds."""
    millis = (clock.now() - _EPOCH) // timedelta(milliseconds=1)
    if not 0 <= millis <= _MAX_TIME_MS:
        raise ValueError(f"time {millis} ms is outside the ULID range 0..{_MAX_TIME_MS}")
    value = (millis << 80) | secrets.randbits(80)
    return _encode(value, _ULID_LENGTH)


def ulid_timestamp_ms(ulid: str) -> int:
    """Return the Unix millisecond time stored in the first 10 characters of ``ulid``."""
    if len(ulid) != _ULID_LENGTH or any(char not in _DECODE for char in ulid) or ulid[0] > "7":
        raise ValueError(f"not a ULID: {ulid!r}")
    millis = 0
    for char in ulid[:10]:
        millis = (millis << 5) | _DECODE[char]
    return millis


def _check_structure(value: Any, path: str) -> None:
    """Reject what json.dumps would silently convert: non-str dict keys and tuples."""
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(
                    f"canonical_json: dict key {key!r} at {path} is {type(key).__name__}; "
                    "only str keys are allowed"
                )
            _check_structure(item, f"{path}[{key!r}]")
    elif isinstance(value, tuple):
        raise TypeError(f"canonical_json: tuple at {path} is not allowed; use a list")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _check_structure(item, f"{path}[{index}]")


def canonical_json(value: Any) -> str:
    """Deterministic JSON text: sorted keys, no whitespace, non-ASCII kept as is.

    Raises ``TypeError`` for non-JSON types, non-``str`` dict keys and tuples, and
    ``ValueError`` for NaN/Infinity.
    """
    _check_structure(value, "$")
    return json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def idempotency_key(scope: str, payload: Any) -> str:
    """Content-derived key: SHA-256 hex of ``canonical_json([scope, payload])`` in UTF-8."""
    text = canonical_json([scope, payload])
    return hashlib.sha256(text.encode("utf-8")).hexdigest()
