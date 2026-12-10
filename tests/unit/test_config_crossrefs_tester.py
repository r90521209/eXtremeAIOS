"""Independent tests for the full-output comparison helper of test_config_crossrefs (XAIOS-110)."""

from __future__ import annotations

import pytest

from tests.unit.test_config_crossrefs import non_message_difference

LEGACY = "WARN  w1\nERROR e1\n\n1 error(s), 1 warning(s)\n"
NEW = "WARN  w1\nERROR e1\nERROR e2\n\n2 error(s), 1 warning(s)\n"


def test_expected_exact_form_is_accepted() -> None:
    assert non_message_difference(NEW, LEGACY) == ""


def test_zero_warning_form_is_accepted() -> None:
    assert non_message_difference("ERROR a\nERROR b\n\n2 error(s), 0 warning(s)\n", "ERROR a\n\n1 error(s), 0 warning(s)\n") == ""


def test_extra_line_before_summary_is_rejected() -> None:
    assert non_message_difference(NEW.replace("\n\n2 error", "\nnote: extra\n\n2 error"), LEGACY) != ""


def test_extra_line_after_summary_is_rejected() -> None:
    assert non_message_difference(NEW + "trailing\n", LEGACY) != ""


def test_extra_blank_line_is_rejected() -> None:
    assert non_message_difference(NEW.replace("\n\n2 error", "\n\n\n2 error"), LEGACY) != ""


def test_missing_summary_is_rejected() -> None:
    assert non_message_difference("WARN  w1\nERROR e1\nERROR e2\n\n", LEGACY) != ""


def test_duplicated_summary_is_rejected() -> None:
    assert non_message_difference(NEW + "2 error(s), 1 warning(s)\n", LEGACY) != ""


@pytest.mark.parametrize("summary", ["1 error(s), 1 warning(s)", "3 error(s), 1 warning(s)", "2 error(s), 0 warning(s)", "2 error(s), 2 warning(s)"])
def test_wrong_summary_counts_are_rejected(summary: str) -> None:
    assert non_message_difference(NEW.replace("2 error(s), 1 warning(s)", summary), LEGACY) != ""


def test_error_and_warn_lines_need_no_particular_order() -> None:
    shuffled = "ERROR e2\nERROR e1\nWARN  w1\n\n2 error(s), 1 warning(s)\n"
    assert non_message_difference(shuffled, LEGACY) == ""


def test_non_message_line_order_is_respected() -> None:
    legacy = "note: a\nnote: b\nERROR e1\n\n1 error(s), 0 warning(s)\n"
    same = "note: a\nnote: b\nERROR e1\nERROR e2\n\n2 error(s), 0 warning(s)\n"
    swapped = "note: b\nnote: a\nERROR e1\nERROR e2\n\n2 error(s), 0 warning(s)\n"
    assert non_message_difference(same, legacy) == ""
    assert non_message_difference(swapped, legacy) != ""


def test_unparsable_summary_fails_instead_of_skipping() -> None:
    assert non_message_difference(NEW.replace("error(s)", "errors"), LEGACY) != ""
    assert non_message_difference(NEW, LEGACY.replace("error(s)", "errors")) != ""
