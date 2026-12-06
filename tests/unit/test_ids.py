"""aios.common.ids: ULIDs and content-derived idempotency keys."""

import hashlib
import json
import re
from datetime import UTC, datetime, timedelta

import pytest
from aios.common import clock, ids

T = datetime(2026, 12, 6, 9, 30, 0, 123456, tzinfo=UTC)
T_MS = 1796549400123  # Unix milliseconds of T (microseconds truncated)

ULID_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")


def test_t_ms_constant_is_right():
    assert T_MS == int((T - datetime(1970, 1, 1, tzinfo=UTC)).total_seconds() * 1000)


def test_ulid_format_and_time():
    with clock.use_clock(clock.FixedClock(T)):
        value = ids.new_ulid()
    assert ULID_RE.match(value)
    assert not set(value) & set("ILOU")
    assert value[0] <= "7"
    assert ids.ulid_timestamp_ms(value) == T_MS


def test_ulid_time_prefix_decodes_by_hand():
    with clock.use_clock(clock.FixedClock(T)):
        value = ids.new_ulid()
    millis = 0
    for char in value[:10]:
        millis = millis * 32 + "0123456789ABCDEFGHJKMNPQRSTVWXYZ".index(char)
    assert millis == T_MS


def test_ten_thousand_ulids_are_unique():
    with clock.use_clock(clock.FixedClock(T)):
        values = [ids.new_ulid() for _ in range(10_000)]
    assert len(set(values)) == 10_000
    assert all(ULID_RE.match(value) for value in values)


def test_ulid_order_follows_time():
    fixed = clock.FixedClock(T)
    with clock.use_clock(fixed):
        earlier = ids.new_ulid()
        fixed.advance(timedelta(milliseconds=1))
        later = ids.new_ulid()
        fixed.advance(timedelta(days=400))
        much_later = ids.new_ulid()
    assert earlier < later < much_later


def test_ulid_uses_default_clock():
    before = int(datetime.now(UTC).timestamp() * 1000)
    value = ids.new_ulid()
    after = int(datetime.now(UTC).timestamp() * 1000)
    assert before - 1 <= ids.ulid_timestamp_ms(value) <= after + 1


def test_ulid_time_out_of_range():
    before_epoch = clock.FixedClock(datetime(1969, 12, 31, tzinfo=UTC))
    with clock.use_clock(before_epoch), pytest.raises(ValueError):
        ids.new_ulid()


@pytest.mark.parametrize("bad", ["", "0" * 25, "8" + "0" * 25, "0" * 25 + "U", "0" * 25 + "a"])
def test_ulid_timestamp_rejects_non_ulid(bad):
    with pytest.raises(ValueError):
        ids.ulid_timestamp_ms(bad)


# --- canonical JSON and idempotency keys --------------------------------------------------


def test_canonical_json_format():
    assert ids.canonical_json({"b": 1, "a": [1, {"d": 2, "c": "x"}]}) == '{"a":[1,{"c":"x","d":2}],"b":1}'


def test_canonical_json_keeps_non_ascii():
    text = ids.canonical_json({"客戶": "台灣製造"})
    assert text == '{"客戶":"台灣製造"}'


def test_canonical_json_chinese_bytes_are_fixed():
    # Exact UTF-8 bytes, so Windows and Linux produce the same hash input.
    text = ids.canonical_json({"name": "訂單"})
    assert text.encode("utf-8") == b'{"name":"\xe8\xa8\x82\xe5\x96\xae"}'


@pytest.mark.parametrize("value", [{1, 2}, datetime(2026, 1, 1, tzinfo=UTC), b"bytes", object()])
def test_canonical_json_rejects_unserialisable(value):
    with pytest.raises(TypeError):
        ids.canonical_json({"v": value})


def test_idempotency_key_definition():
    payload = {"order_id": "SO-1", "qty": 3, "備註": "急件"}
    key = ids.idempotency_key("gateway.submit", payload)
    expected_text = json.dumps(
        ["gateway.submit", payload], sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    assert key == hashlib.sha256(expected_text.encode("utf-8")).hexdigest()
    assert re.fullmatch(r"[0-9a-f]{64}", key)


def test_idempotency_key_chinese_is_stable():
    # Pinned value: the same on every platform.
    expected = hashlib.sha256('["s",{"名稱":"訂單"}]'.encode()).hexdigest()
    assert ids.idempotency_key("s", {"名稱": "訂單"}) == expected


def test_idempotency_key_ignores_key_order():
    first = ids.idempotency_key("s", {"a": 1, "b": {"x": 1, "y": 2}})
    second = ids.idempotency_key("s", {"b": {"y": 2, "x": 1}, "a": 1})
    assert first == second


def test_idempotency_key_differs_on_scope_or_value():
    base = ids.idempotency_key("s", {"a": 1, "b": 2})
    assert ids.idempotency_key("t", {"a": 1, "b": 2}) != base
    assert ids.idempotency_key("s", {"a": 1, "b": 3}) != base
    assert ids.idempotency_key("s", {"a": 2, "b": 2}) != base
    assert ids.idempotency_key("s", {"a": 1, "b": "2"}) != base


def test_idempotency_key_rejects_unserialisable():
    with pytest.raises(TypeError):
        ids.idempotency_key("s", {"when": datetime(2026, 1, 1, tzinfo=UTC)})


NON_FINITE = [float("nan"), float("inf"), float("-inf")]
NON_FINITE_IDS = ["nan", "inf", "-inf"]


def _placements(number):
    """The number at top level, nested in an object, and nested in a list."""
    return [number, {"v": number}, [1, {"a": [number]}]]


@pytest.mark.parametrize("number", NON_FINITE, ids=NON_FINITE_IDS)
def test_canonical_json_rejects_non_finite(number):
    for value in _placements(number):
        with pytest.raises(ValueError):
            ids.canonical_json(value)


@pytest.mark.parametrize("number", NON_FINITE, ids=NON_FINITE_IDS)
def test_idempotency_key_rejects_non_finite(number):
    for value in _placements(number):
        with pytest.raises(ValueError):
            ids.idempotency_key("s", value)


NON_STR_KEYS = [1, None, 1.5, True, False]
NON_STR_KEY_IDS = ["int", "none", "float", "true", "false"]


@pytest.mark.parametrize("key", NON_STR_KEYS, ids=NON_STR_KEY_IDS)
def test_canonical_json_rejects_non_str_keys(key):
    with pytest.raises(TypeError) as info:
        ids.canonical_json({key: "a"})
    assert repr(key) in str(info.value)
    with pytest.raises(TypeError):
        ids.idempotency_key("s", {key: "a"})


def test_int_key_does_not_collide_with_str_key():
    assert re.fullmatch(r"[0-9a-f]{64}", ids.idempotency_key("s", {"1": "a"}))
    with pytest.raises(TypeError):
        ids.idempotency_key("s", {1: "a"})


def test_mixed_key_types_give_clear_error():
    with pytest.raises(TypeError, match="only str keys"):
        ids.canonical_json({"a": 1, 2: "b"})


def test_nested_non_str_key_in_list_reports_path():
    with pytest.raises(TypeError) as info:
        ids.canonical_json({"items": [{"ok": 1}, {7: "x"}]})
    message = str(info.value)
    assert "7" in message
    assert "$['items'][1]" in message
    with pytest.raises(TypeError):
        ids.idempotency_key("s", [{"ok": 1}, {7: "x"}])


@pytest.mark.parametrize("value", [(1, 2), {"a": (1,)}, [1, ("x",)], ()])
def test_canonical_json_rejects_tuples(value):
    with pytest.raises(TypeError, match="tuple"):
        ids.canonical_json(value)
    with pytest.raises(TypeError, match="tuple"):
        ids.idempotency_key("s", value)
