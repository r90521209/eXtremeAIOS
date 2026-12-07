"""aios.evidence.chain: secret-key masking (XAIOS-37)."""

from __future__ import annotations

import copy
import json
import logging

import pytest
from aios.evidence.chain import append, verify

ACTOR = {"type": "agent", "id": "a1"}


def _records(env, case="C-1"):
    path = env / "evidence" / f"{case}.jsonl"
    return [json.loads(line) for line in path.read_bytes().split(b"\n")[:-1]]


@pytest.mark.parametrize(
    "key",
    ["token", "Password", "SECRET", "authorization", "access_token", "apiToken",
     "client-secret", "X-Authorization", "passwordHash"],
)  # fmt: skip
def test_secret_keys_are_masked(evidence_env, key):
    append("C-1", "decision", ACTOR, "s", data={key: {"any": "thing"}, "ok": 1})
    data = _records(evidence_env)[0]["data"]
    assert data[key] == "[MASKED]"
    assert data["_masked"] == [key]
    assert data["ok"] == 1
    assert verify("C-1").ok


@pytest.mark.parametrize("key", ["input_tokens", "tokens_used", "secretary_count", "summary"])
def test_non_secret_keys_are_kept(evidence_env, key):
    append("C-1", "decision", ACTOR, "s", data={key: 5})
    assert _records(evidence_env)[0]["data"] == {key: 5}


@pytest.mark.parametrize("value", [1, None, True, ["a", "b"], {"x": 1}, "text"])
def test_value_of_any_type_is_replaced(evidence_env, value):
    append("C-1", "decision", ACTOR, "s", data={"token": value})
    assert _records(evidence_env)[0]["data"]["token"] == "[MASKED]"


def test_nested_paths_sorted_and_logged_without_values(evidence_env, caplog):
    data = {
        "items": [{"a": 1}, {"client_secret": "s3cr3t-value"}],
        "headers": {"Authorization": "Bearer abc"},
        "z": {"password": "pw-value"},
    }
    with caplog.at_level(logging.WARNING, logger="aios.evidence.chain"):
        append("C-1", "decision", ACTOR, "s", data=data)
    expected = ["headers.Authorization", "items[1].client_secret", "z.password"]
    assert _records(evidence_env)[0]["data"]["_masked"] == expected
    text = caplog.text
    assert all(p in text for p in expected)
    assert "s3cr3t-value" not in text and "Bearer abc" not in text and "pw-value" not in text
    assert [r.levelno for r in caplog.records] == [logging.WARNING]


def test_list_index_zero_path(evidence_env):
    append("C-1", "decision", ACTOR, "s", data={"items": [{"client_secret": "x"}]})
    assert _records(evidence_env)[0]["data"]["_masked"] == ["items[0].client_secret"]


def test_string_values_are_not_inspected(evidence_env):
    data = {"note": "password=hunter2 token: abc"}
    append("C-1", "decision", ACTOR, "s", data=data)
    assert _records(evidence_env)[0]["data"] == data


def test_no_masked_key_without_hits(evidence_env, caplog):
    with caplog.at_level(logging.WARNING):
        append("C-1", "decision", ACTOR, "s", data={"a": [{"b": 1}]})
    assert "_masked" not in _records(evidence_env)[0]["data"]
    assert not caplog.records


def test_callers_data_is_not_mutated(evidence_env):
    data = {"token": "x", "n": [{"password": "y"}]}
    before = copy.deepcopy(data)
    append("C-1", "decision", ACTOR, "s", data=data)
    assert data == before


def test_masking_happens_before_hashing(evidence_env):
    append("C-1", "decision", ACTOR, "s", data={"token": "one"})
    append("C-1", "decision", ACTOR, "s", data={"token": "two"})
    first, second = _records(evidence_env)
    assert first["data"] == second["data"]
    assert b"one" not in (evidence_env / "evidence" / "C-1.jsonl").read_bytes()
    assert verify("C-1").ok
