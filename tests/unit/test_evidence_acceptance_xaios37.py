"""XAIOS-37 acceptance tests (masking, blobs, read), derived from the story spec only."""

from __future__ import annotations

import copy
import hashlib
import json
import logging
from pathlib import Path

import pytest
from aios.common.ids import canonical_json
from aios.evidence import chain
from aios.evidence.chain import ChainBroken, append, read, verify

ACTOR = {"type": "agent", "id": "a1"}
ZERO = "0" * 64


def _add(case: str = "C-1", kind: str = "decision", data=None, **kw) -> str:
    return append(case, kind, ACTOR, "s", data=data, **kw)


def _chain_file(env: Path, case: str = "C-1") -> Path:
    return env / "evidence" / f"{case}.jsonl"


def _lines(env: Path, case: str = "C-1") -> list[dict]:
    raw = _chain_file(env, case).read_bytes()
    return [json.loads(x) for x in raw.split(b"\n") if x]


def _rec_data(env: Path, case: str = "C-1") -> dict:
    return _lines(env, case)[-1]["data"]


def _blob_dir(env: Path) -> Path:
    return env / "evidence" / "blobs"


def _big(n_bytes: int) -> dict:
    """data whose canonical JSON is exactly n_bytes bytes: {"x":"aaa..."}."""
    overhead = len(canonical_json({"x": ""}).encode("utf-8"))
    d = {"x": "a" * (n_bytes - overhead)}
    assert len(canonical_json(d).encode("utf-8")) == n_bytes
    return d


# ---------------------------------------------------------------- masking

MASKS = [
    "token", "Password", "SECRET", "authorization", "access_token", "apiToken",
    "client-secret", "X-Authorization", "passwordHash",
]  # fmt: skip
NO_MASK = ["input_tokens", "tokens_used", "secretary_count", "summary"]


@pytest.mark.parametrize("key", MASKS)
def test_masks_key(evidence_env, key):
    _add(data={key: "v", "ok": 1})
    d = _rec_data(evidence_env)
    assert d[key] == "[MASKED]"
    assert d["ok"] == 1
    assert d["_masked"] == [key]


@pytest.mark.parametrize("key", NO_MASK)
def test_does_not_mask_key(evidence_env, key):
    _add(data={key: "v"})
    assert _rec_data(evidence_env) == {key: "v"}


@pytest.mark.parametrize("value", [123, None, True, {"a": 1}, [1, 2], 1.5, ""])
def test_mask_replaces_value_of_any_type(evidence_env, value):
    _add(data={"token": value})
    assert _rec_data(evidence_env) == {"token": "[MASKED]", "_masked": ["token"]}


def test_nested_dict_and_list_paths_sorted(evidence_env):
    _add(data={
        "items": [{"client_secret": "x", "n": 1}, {"fine": 1}, {"nested": [{"Password": "p"}]}],
        "headers": {"Authorization": "Bearer abc", "Accept": "x"},
        "a": {"b": {"token": 1}},
    })  # fmt: skip
    d = _rec_data(evidence_env)
    assert d["_masked"] == [
        "a.b.token", "headers.Authorization", "items[0].client_secret",
        "items[2].nested[0].Password",
    ]  # fmt: skip
    assert d["items"][0] == {"client_secret": "[MASKED]", "n": 1}
    assert d["headers"]["Accept"] == "x"
    assert d["a"]["b"]["token"] == "[MASKED]"


def test_list_in_list_dict_is_reached(evidence_env):
    _add(data={"rows": [[{"token": "t"}]]})
    d = _rec_data(evidence_env)
    assert d["rows"] == [[{"token": "[MASKED]"}]]
    assert d["_masked"] == ["rows[0][0].token"]


def test_masked_key_with_nested_value_reports_only_outer_path(evidence_env):
    _add(data={"secret": {"token": "x"}})
    assert _rec_data(evidence_env) == {"secret": "[MASKED]", "_masked": ["secret"]}


def test_string_values_not_inspected(evidence_env):
    _add(data={"note": "my password is token secret authorization", "k": "Bearer abc"})
    assert "_masked" not in _rec_data(evidence_env)


def test_no_masked_key_when_nothing_hit(evidence_env):
    _add(data={"a": {"b": [1, {"c": 2}]}})
    assert "_masked" not in _rec_data(evidence_env)
    _add(data=None)
    assert _rec_data(evidence_env) == {}


def test_caller_data_not_mutated(evidence_env):
    data = {"token": "t", "items": [{"client_secret": "s"}], "h": {"Authorization": "a"}}
    before = copy.deepcopy(data)
    _add(data=data)
    assert data == before
    assert "_masked" not in data
    assert data["items"][0]["client_secret"] == "s"


def test_caller_data_not_mutated_when_blobbed(evidence_env):
    data = {"token": "t", "x": "a" * 9000}
    before = copy.deepcopy(data)
    _add(data=data)
    assert data == before


def test_warning_logged_with_paths_not_values(evidence_env, caplog):
    with caplog.at_level(logging.WARNING):
        _add(data={"headers": {"Authorization": "SUPERSECRETVALUE"}, "items": [{"token": "zzz"}]})
    text = "\n".join(r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING)
    assert "headers.Authorization" in text
    assert "items[0].token" in text
    assert "SUPERSECRETVALUE" not in text
    assert "zzz" not in text


def test_no_warning_when_nothing_masked(evidence_env, caplog):
    with caplog.at_level(logging.WARNING):
        _add(data={"a": 1})
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_secret_value_never_reaches_chain_file(evidence_env):
    _add(data={"password": "HUNTER2-UNIQUE", "x": {"api_token": "TOK-UNIQUE"}})
    raw = _chain_file(evidence_env).read_text(encoding="utf-8")
    assert "HUNTER2-UNIQUE" not in raw
    assert "TOK-UNIQUE" not in raw


def test_hash_computed_after_masking_and_verifies(evidence_env):
    _add(data={"token": "AAA"})
    _add(data={"token": "BBB"})  # different secrets, same masked record content
    recs = _lines(evidence_env)
    assert recs[0]["data"] == recs[1]["data"] == {"token": "[MASKED]", "_masked": ["token"]}
    body = {k: v for k, v in recs[0].items() if k != "hash"}
    assert hashlib.sha256(canonical_json(body).encode()).hexdigest() == recs[0]["hash"]
    assert verify("C-1").ok


def _nothing_written(env: Path) -> None:
    assert not _chain_file(env).exists()
    assert not _blob_dir(env).exists() or not list(_blob_dir(env).iterdir())


@pytest.mark.parametrize("key", ["_masked", "_blob"])
def test_caller_supplied_reserved_key_is_rejected_and_nothing_written(evidence_env, key):
    with pytest.raises(ValueError, match="reserved"):
        _add(data={key: {"sha256": "0" * 64, "size": 1}, "ok": 1})
    _nothing_written(evidence_env)


@pytest.mark.parametrize("key", ["_masked", "_blob"])
def test_caller_reserved_key_with_big_data_writes_no_blob(evidence_env, key):
    d = _big(9000)
    d[key] = "x"
    with pytest.raises(ValueError, match="reserved"):
        _add(data=d)
    _nothing_written(evidence_env)


@pytest.mark.parametrize("key", ["_masked", "_blob"])
def test_nested_reserved_named_keys_are_ordinary_data(evidence_env, key):
    _add(data={"outer": {key: 1, "token": "SECRET-VALUE"}, "rows": [{key: 2}]})
    data = _rec_data(evidence_env)
    assert data["outer"] == {key: 1, "token": "[MASKED]"}
    assert data["rows"] == [{key: 2}]
    assert data["_masked"] == ["outer.token"]
    assert verify("C-1").ok


def test_nested_reserved_named_key_is_blobbed_by_normal_rules(evidence_env):
    d = _big(9000)
    d["nested"] = {"_blob": 1, "_masked": 2}
    _add(data=d)
    data = _rec_data(evidence_env)
    assert set(data) == {"_blob"}
    blob = (_blob_dir(evidence_env) / data["_blob"]["sha256"]).read_bytes()
    assert json.loads(blob)["nested"] == {"_blob": 1, "_masked": 2}
    assert verify("C-1").ok


def test_tuple_in_data_raises_typeerror_and_writes_nothing(evidence_env):
    with pytest.raises(TypeError):
        _add(data={"items": ({"token": "x-secret-value"},)})
    _nothing_written(evidence_env)
    for path in (evidence_env / "evidence").rglob("*"):
        if path.is_file():
            assert b"x-secret-value" not in path.read_bytes()


# ---------------------------------------------------------------- blobs


def test_exactly_8192_bytes_stays_inline(evidence_env):
    d = _big(8192)
    _add(data=d)
    assert _rec_data(evidence_env) == d
    assert not _blob_dir(evidence_env).exists() or not list(_blob_dir(evidence_env).iterdir())


def test_8193_bytes_goes_to_blob(evidence_env):
    d = _big(8193)
    _add(data=d)
    body = canonical_json(d).encode("utf-8")
    h = hashlib.sha256(body).hexdigest()
    assert _rec_data(evidence_env) == {"_blob": {"sha256": h, "size": 8193}}
    f = _blob_dir(evidence_env) / h
    assert f.read_bytes() == body
    assert verify("C-1").ok


def test_threshold_counts_utf8_bytes_not_characters(evidence_env):
    # 3000 CJK chars = 9000 bytes but only 3000 chars
    d = {"x": "中" * 3000}
    _add(data=d)
    data = _rec_data(evidence_env)
    assert "_blob" in data
    assert data["_blob"]["size"] == len(canonical_json(d).encode("utf-8"))
    assert data["_blob"]["size"] > 8192


def test_blob_file_named_sha256_of_exact_bytes(evidence_env):
    d = {"k": "v" * 9000}
    _add(data=d)
    files = [p for p in _blob_dir(evidence_env).iterdir()]
    assert len(files) == 1
    assert files[0].name == hashlib.sha256(files[0].read_bytes()).hexdigest()
    assert json.loads(files[0].read_bytes().decode("utf-8")) == d


def test_no_temp_files_left_behind(evidence_env):
    _add(data=_big(9000))
    assert [p.name for p in _blob_dir(evidence_env).iterdir() if p.name.startswith(".")] == []
    assert len(list(_blob_dir(evidence_env).iterdir())) == 1


def test_blob_with_masking_keeps_masked_in_blob_object_and_secret_out_of_blob(evidence_env):
    d = {"token": "SECRET-VALUE-XYZ", "x": "a" * 9000, "n": {"password": "p"}}
    _add(data=d)
    data = _rec_data(evidence_env)
    assert set(data) == {"_blob", "_masked"}
    assert data["_masked"] == ["n.password", "token"]
    blob = (_blob_dir(evidence_env) / data["_blob"]["sha256"]).read_bytes()
    assert b"SECRET-VALUE-XYZ" not in blob
    assert json.loads(blob)["token"] == "[MASKED]"
    assert "_masked" not in json.loads(blob)
    assert verify("C-1").ok


def test_masking_can_shrink_below_threshold_and_stays_inline(evidence_env):
    _add(data={"token": "a" * 20000})
    assert _rec_data(evidence_env) == {"token": "[MASKED]", "_masked": ["token"]}
    assert not _blob_dir(evidence_env).exists() or not list(_blob_dir(evidence_env).iterdir())


def test_blob_dedupe_same_content_not_rewritten(evidence_env):
    d = {"x": "a" * 9000}
    _add(data=d)
    blob = next(_blob_dir(evidence_env).iterdir())
    ino, mtime = blob.stat().st_ino, blob.stat().st_mtime_ns
    _add(data=d)
    assert len(list(_blob_dir(evidence_env).iterdir())) == 1
    assert (blob.stat().st_ino, blob.stat().st_mtime_ns) == (ino, mtime)
    recs = _lines(evidence_env)
    assert recs[0]["data"] == recs[1]["data"]
    assert verify("C-1").ok and verify("C-1").records == 2


def test_blob_dedupe_across_cases(evidence_env):
    d = {"x": "a" * 9000}
    _add("C-1", data=d)
    _add("C-2", data=d)
    assert len(list(_blob_dir(evidence_env).iterdir())) == 1
    assert verify("C-1").ok and verify("C-2").ok


def test_existing_mismatching_blob_raises_chainbroken_and_is_not_overwritten(evidence_env):
    d = {"x": "a" * 9000}
    h = hashlib.sha256(canonical_json(d).encode()).hexdigest()
    _blob_dir(evidence_env).mkdir(parents=True)
    target = _blob_dir(evidence_env) / h
    target.write_bytes(b"tampered")
    with pytest.raises(ChainBroken):
        _add(data=d)
    assert target.read_bytes() == b"tampered"
    assert not _chain_file(evidence_env).exists()  # no record referencing it was written


def test_failure_before_chain_write_never_leaves_dangling_reference(evidence_env, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk")

    monkeypatch.setattr(chain.os, "fsync", boom)
    with pytest.raises(OSError):
        _add(data={"x": "a" * 9000})
    monkeypatch.undo()
    # either no chain line, or every referenced blob exists
    if _chain_file(evidence_env).exists():
        assert verify("C-1").ok
    leftovers = [p for p in _blob_dir(evidence_env).iterdir()] if _blob_dir(evidence_env).exists() else []
    assert len(leftovers) <= 1


def test_blob_written_before_chain_line(evidence_env, monkeypatch):
    seen = {}
    orig = chain._write_blob

    def spy(content, digest):
        seen["chain_existed"] = _chain_file(evidence_env).exists()
        orig(content, digest)
        seen["blob_exists"] = (_blob_dir(evidence_env) / digest).exists()

    monkeypatch.setattr(chain, "_write_blob", spy)
    _add(data={"x": "a" * 9000})
    assert seen == {"chain_existed": False, "blob_exists": True}


def test_invalid_input_with_big_data_creates_no_blob(evidence_env):
    with pytest.raises((ValueError, TypeError)):
        append("C-1", "not_a_kind", ACTOR, "s", data={"x": "a" * 9000})
    assert not _blob_dir(evidence_env).exists() or not list(_blob_dir(evidence_env).iterdir())


def test_verify_blob_mismatch_one_byte_changed(evidence_env):
    _add(data={"ok": 1})
    rid = _add(data={"x": "a" * 9000})
    _add(data={"ok": 2})
    blob = next(_blob_dir(evidence_env).iterdir())
    raw = bytearray(blob.read_bytes())
    raw[10] ^= 0x01
    blob.write_bytes(bytes(raw))
    r = verify("C-1")
    assert not r.ok
    assert r.reason == "blob_mismatch"
    assert r.break_line == 2
    assert r.first_break_at == rid
    assert r.records == 1


def test_verify_blob_mismatch_appended_byte(evidence_env):
    _add(data={"x": "a" * 9000})
    blob = next(_blob_dir(evidence_env).iterdir())
    blob.write_bytes(blob.read_bytes() + b" ")
    assert verify("C-1").reason == "blob_mismatch"


def test_verify_blob_missing(evidence_env):
    _add(data={"ok": 1})
    rid = _add(data={"x": "a" * 9000})
    next(_blob_dir(evidence_env).iterdir()).unlink()
    r = verify("C-1")
    assert (r.ok, r.reason, r.break_line, r.first_break_at) == (False, "blob_missing", 2, rid)


def test_verify_ok_when_blob_intact_and_orphan_blob_is_harmless(evidence_env):
    _add(data={"x": "a" * 9000})
    (_blob_dir(evidence_env) / ("f" * 64)).write_bytes(b"orphan")
    assert verify("C-1").ok


def test_verify_blob_ref_with_traversal_digest_is_not_followed(evidence_env):
    # A forged-but-self-consistent line whose blob digest is not 64 hex must not read outside blobs/.
    _add(data={"x": 1})
    p = _chain_file(evidence_env)
    rec = json.loads(p.read_bytes().split(b"\n")[0])
    rec["data"] = {"_blob": {"sha256": "../../x", "size": 1}}
    rec.pop("hash")
    rec["hash"] = hashlib.sha256(canonical_json(rec).encode()).hexdigest()
    p.write_bytes(canonical_json(rec).encode() + b"\n")
    r = verify("C-1")
    assert not r.ok and r.reason in {"blob_mismatch", "blob_missing"}


# ---------------------------------------------------------------- read


@pytest.fixture
def seeded(evidence_env):
    ids_ = {}
    plan = [
        ("run_started", None), ("tool_call", "s1"), ("decision", "s1"), ("tool_call", "s2"),
        ("approval", "s2"), ("tool_call", "s1"), ("run_finished", None),
    ]  # fmt: skip
    for i, (kind, step) in enumerate(plan):
        ids_[i] = append("C-1", kind, ACTOR, f"r{i}", data={"i": i}, step_id=step)
    return ids_


def test_read_all_in_file_order(seeded):
    out = read("C-1")
    assert [r["summary"] for r in out] == [f"r{i}" for i in range(7)]
    assert all(isinstance(r, dict) for r in out)
    assert [r["record_id"] for r in out] == [seeded[i] for i in range(7)]


def test_read_kinds_any_of(seeded):
    assert [r["summary"] for r in read("C-1", kinds=["tool_call"])] == ["r1", "r3", "r5"]
    out = read("C-1", kinds=["approval", "decision"])
    assert [r["summary"] for r in out] == ["r2", "r4"]


def test_read_kinds_accepts_tuple_set(seeded):
    assert len(read("C-1", kinds=("tool_call",))) == 3
    assert len(read("C-1", kinds={"tool_call", "decision"})) == 4


def test_read_step_id_exact(seeded):
    assert [r["summary"] for r in read("C-1", step_id="s1")] == ["r1", "r2", "r5"]
    assert read("C-1", step_id="s") == []
    assert read("C-1", step_id="S1") == []


def test_read_kinds_and_step_id_anded(seeded):
    out = read("C-1", kinds=["tool_call"], step_id="s1")
    assert [r["summary"] for r in out] == ["r1", "r5"]


def test_read_limit_latest_n_oldest_first(seeded):
    assert [r["summary"] for r in read("C-1", limit=3)] == ["r4", "r5", "r6"]
    assert [r["summary"] for r in read("C-1", limit=1)] == ["r6"]
    assert len(read("C-1", limit=100)) == 7


def test_read_limit_applies_after_filtering(seeded):
    out = read("C-1", kinds=["tool_call"], limit=2)
    assert [r["summary"] for r in out] == ["r3", "r5"]
    out = read("C-1", step_id="s1", kinds=["tool_call"], limit=1)
    assert [r["summary"] for r in out] == ["r5"]


@pytest.mark.parametrize("limit", [0, -1, -100])
def test_read_limit_non_positive_raises(seeded, limit):
    with pytest.raises(ValueError):
        read("C-1", limit=limit)


def test_read_limit_non_int_raises(seeded):
    with pytest.raises(ValueError):
        read("C-1", limit=True)


def test_read_unknown_kind_raises(seeded):
    with pytest.raises(ValueError):
        read("C-1", kinds=["tool_call", "bogus"])


def test_read_unknown_kind_raises_even_if_file_missing(evidence_env):
    with pytest.raises(ValueError):
        read("C-NONE", kinds=["bogus"])
    with pytest.raises(ValueError):
        read("C-NONE", limit=0)


def test_read_kinds_plain_string_rejected(seeded):
    with pytest.raises(ValueError):
        read("C-1", kinds="tool_call")


def test_read_empty_kinds_list_matches_nothing_or_all_but_does_not_crash(seeded):
    assert isinstance(read("C-1", kinds=[]), list)


def test_read_missing_file_returns_empty_list(evidence_env):
    assert read("C-NONE") == []
    assert read("C-NONE", kinds=["decision"], step_id="x", limit=3) == []


def test_read_invalid_case_id_raises_value_error(evidence_env):
    with pytest.raises(ValueError):
        read("../x")


def test_read_unparsable_line_raises_chainbroken(seeded, evidence_env):
    p = _chain_file(evidence_env)
    lines = p.read_bytes().split(b"\n")
    lines[3] = b"{not json"
    p.write_bytes(b"\n".join(lines))
    with pytest.raises(ChainBroken):
        read("C-1")
    # even when a filter would have skipped that line
    with pytest.raises(ChainBroken):
        read("C-1", kinds=["run_started"])
    with pytest.raises(ChainBroken):
        read("C-1", limit=1)


def test_read_invalid_utf8_line_raises_chainbroken(seeded, evidence_env):
    p = _chain_file(evidence_env)
    p.write_bytes(p.read_bytes() + b"\xff\xfe\n")
    with pytest.raises(ChainBroken):
        read("C-1")


def test_read_non_object_line_raises_chainbroken(seeded, evidence_env):
    p = _chain_file(evidence_env)
    p.write_bytes(p.read_bytes() + b"[1,2]\n")
    with pytest.raises(ChainBroken):
        read("C-1")


def test_read_unterminated_last_line_raises_chainbroken(seeded, evidence_env):
    p = _chain_file(evidence_env)
    p.write_bytes(p.read_bytes() + b'{"partial":')
    with pytest.raises(ChainBroken):
        read("C-1")


def test_read_blank_line_is_not_skipped(seeded, evidence_env):
    p = _chain_file(evidence_env)
    p.write_bytes(p.read_bytes() + b"\n")
    with pytest.raises(ChainBroken):
        read("C-1")


def test_read_does_not_expand_blob(evidence_env):
    _add(data={"x": "a" * 9000, "token": "t"})
    out = read("C-1")
    assert set(out[0]["data"]) == {"_blob", "_masked"}
    assert out[0]["data"]["_blob"]["size"] > 8192


def test_read_does_not_verify_chain(evidence_env):
    _add(data={"x": "a" * 9000})
    next(_blob_dir(evidence_env).iterdir()).unlink()  # verify would say blob_missing
    assert len(read("C-1")) == 1
    p = _chain_file(evidence_env)
    rec = json.loads(p.read_bytes())
    rec["summary"] = "tampered"  # hash no longer matches
    p.write_bytes(json.dumps(rec).encode() + b"\n")  # not even canonical
    assert read("C-1")[0]["summary"] == "tampered"


def test_read_is_read_only(seeded, evidence_env):
    p = _chain_file(evidence_env)
    before = p.read_bytes()
    read("C-1", kinds=["tool_call"], limit=1)
    assert p.read_bytes() == before


def test_read_returns_independent_copies(seeded):
    a = read("C-1")
    a[0]["summary"] = "mutated"
    assert read("C-1")[0]["summary"] == "r0"


def test_read_after_blob_chain_still_verifies(evidence_env):
    _add(kind="decision", data={"x": "a" * 9000})
    _add(kind="tool_call", data={"t": "ok"}, step_id="s")
    assert verify("C-1").ok
    assert [r["kind"] for r in read("C-1")] == ["decision", "tool_call"]


# ---------------------------------------------------------------- round 2 (tester)

R2_SECRET = "R2-SECRET-VALUE-9f3a"


def _no_files_at_all(env: Path) -> None:
    root = env / "evidence"
    assert not root.exists() or not [p for p in root.rglob("*") if p.is_file()]


def _all_bytes(env: Path) -> bytes:
    root = env / "evidence"
    return b"".join(p.read_bytes() for p in root.rglob("*") if p.is_file()) if root.exists() else b""


@pytest.mark.parametrize("key", ["_masked", "_blob"])
@pytest.mark.parametrize("value", [None, {}, [], [1], "x", 0, False])
def test_r2_reserved_key_any_value_rejected(evidence_env, key, value):
    with pytest.raises(ValueError, match="reserved"):
        _add(data={key: value})
    _no_files_at_all(evidence_env)


def test_r2_both_reserved_keys_listed_in_message(evidence_env):
    with pytest.raises(ValueError) as exc:
        _add(data={"_masked": 1, "_blob": 2, "a": 3})
    assert "_masked" in str(exc.value) and "_blob" in str(exc.value)
    _no_files_at_all(evidence_env)


@pytest.mark.parametrize("big", [False, True])
@pytest.mark.parametrize("key", ["_masked", "_blob"])
def test_r2_reject_leaves_no_files_even_with_secret_and_big(evidence_env, key, big):
    d = _big(9000) if big else {}
    d.update({"password": R2_SECRET, "api_token": R2_SECRET, key: R2_SECRET, "ok": 1})
    with pytest.raises(ValueError) as exc:
        _add(data=d)
    assert R2_SECRET not in str(exc.value)
    _no_files_at_all(evidence_env)
    assert R2_SECRET.encode() not in _all_bytes(evidence_env)


def test_r2_reject_after_existing_record_leaves_chain_unchanged(evidence_env):
    _add(data={"a": 1})
    before = _chain_file(evidence_env).read_bytes()
    with pytest.raises(ValueError):
        _add(data={"_blob": 1})
    assert _chain_file(evidence_env).read_bytes() == before
    assert verify("C-1").ok


def test_r2_reject_logs_no_secret(evidence_env, caplog):
    caplog.set_level(logging.DEBUG)
    with pytest.raises(ValueError):
        _add(data={"_masked": 1, "token": R2_SECRET})
    assert R2_SECRET not in caplog.text


def test_r2_reserved_key_check_precedes_nothing_else_leaks_error_values(evidence_env):
    with pytest.raises(ValueError) as exc:
        _add(data={"_blob": {"sha256": R2_SECRET}})
    assert R2_SECRET not in str(exc.value)


def test_r2_nested_in_list_of_dicts_masked_and_ordinary(evidence_env):
    _add(data={"rows": [{"_masked": 1, "_blob": 2, "token": R2_SECRET}, [{"_blob": 3}]]})
    data = _rec_data(evidence_env)
    assert data["rows"][0] == {"_masked": 1, "_blob": 2, "token": "[MASKED]"}
    assert data["rows"][1] == [{"_blob": 3}]
    assert data["_masked"] == ["rows[0].token"] or data["_masked"] == ["rows.0.token"] or (
        len(data["_masked"]) == 1 and data["_masked"][0].endswith("token")
    )
    assert R2_SECRET.encode() not in _all_bytes(evidence_env)
    assert verify("C-1").ok


def test_r2_nested_in_list_of_dicts_blobbed(evidence_env):
    d = _big(9000)
    d["rows"] = [{"_blob": 1, "_masked": 2, "password": R2_SECRET}]
    _add(data=d)
    data = _rec_data(evidence_env)
    assert set(data) == {"_blob", "_masked"}
    blob = (_blob_dir(evidence_env) / data["_blob"]["sha256"]).read_bytes()
    assert json.loads(blob)["rows"] == [{"_blob": 1, "_masked": 2, "password": "[MASKED]"}]
    assert R2_SECRET.encode() not in _all_bytes(evidence_env)
    assert verify("C-1").ok


def test_r2_platform_made_blob_record_verifies_and_read_returns_it(evidence_env):
    d = _big(9000)
    rid = _add(data=d)
    recs = read("C-1")
    assert recs[0]["record_id"] == rid
    assert set(recs[0]["data"]) == {"_blob"}
    assert recs[0]["data"]["_blob"]["size"] == 9000
    assert verify("C-1").ok
    # a following normal append still chains on the blob record
    _add(data={"y": 1})
    assert verify("C-1").ok and len(read("C-1")) == 2


def test_r2_blob_plus_masked_record_verifies_and_read_returns_it(evidence_env):
    d = _big(9000)
    d["token"] = R2_SECRET
    _add(data=d)
    rec = read("C-1")[0]
    assert set(rec["data"]) == {"_blob", "_masked"} and rec["data"]["_masked"] == ["token"]
    assert verify("C-1").ok


@pytest.mark.parametrize("key", ["_Masked", "_BLOB", "_masked ", "__blob", "blob", "masked"])
def test_r2_case_variants_are_ordinary_keys(evidence_env, key):
    # Spec reserves exactly _masked/_blob; look-alikes are ordinary data (documented behaviour).
    _add(data={key: 1})
    assert _rec_data(evidence_env) == {key: 1}
    assert verify("C-1").ok


def test_r2_case_variant_cannot_spoof_blob_ref_for_verify(evidence_env):
    _add(data={"_Blob": {"sha256": "0" * 64, "size": 1}})
    assert verify("C-1").ok  # not interpreted as a blob reference


def test_r2_summary_actor_refs_cannot_inject_reserved_data_keys(evidence_env):
    _add(data={"a": 1})
    try:
        append(
            "C-1", "decision", {"type": "agent", "id": "a1", "_blob": 1}, "_blob",
            data={"a": 1}, refs=[{"_blob": {"sha256": "0" * 64, "size": 1}}],
        )
    except (ValueError, TypeError):
        pass  # schema may reject extra keys; either outcome is fine
    for rec in _lines(evidence_env):
        # the top-level data of every record never holds a caller-made _blob/_masked
        assert set(rec["data"]) <= {"a"}
    assert verify("C-1").ok


def test_r2_none_data_and_empty_data_unaffected(evidence_env):
    _add(data=None)
    _add(data={})
    assert [r["data"] for r in read("C-1")] == [{}, {}]
    assert verify("C-1").ok


def test_r2_dict_subclass_with_reserved_key_rejected(evidence_env):
    from collections import OrderedDict

    with pytest.raises(ValueError, match="reserved"):
        _add(data=OrderedDict([("_blob", 1)]))
    _no_files_at_all(evidence_env)


def test_r2_tuple_in_data_does_not_leak_secret_in_error(evidence_env, caplog):
    caplog.set_level(logging.DEBUG)
    with pytest.raises(TypeError) as exc:
        _add(data={"t": ({"password": R2_SECRET},)})
    assert R2_SECRET not in str(exc.value)
    assert R2_SECRET not in caplog.text
    _no_files_at_all(evidence_env)
