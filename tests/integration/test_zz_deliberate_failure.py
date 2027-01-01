def test_deliberate_failure() -> None:
    raise AssertionError("XAIOS-351: temporary, proves that one failing shard fails quality")
