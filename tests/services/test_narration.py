"""Narration cleaning (N5 / L16)."""

import pytest

from app.services.narration import NarrationTooLong, NoteTooLong, clean_narration, clean_note


def test_none_and_empty_become_none():
    assert clean_narration(None) is None
    assert clean_narration("") is None
    assert clean_narration("   \n\t ") is None
    assert clean_narration("​\x00\x07") is None


def test_trim_and_collapse_spaces():
    assert clean_narration("  rent   for   december  ") == "rent for december"


def test_newline_and_tab_become_one_space():
    assert clean_narration("line one\nline two") == "line one line two"
    assert clean_narration("a\t\tb\r\nc") == "a b c"


def test_control_and_format_characters_stripped():
    assert clean_narration("ab\x00c\x07d​e") == "abcde"


def test_markup_is_kept_as_plain_text():
    assert clean_narration("<b>hi</b> & bye") == "<b>hi</b> & bye"


def test_100_characters_accepted_101_rejected():
    assert clean_narration("a" * 100) == "a" * 100
    with pytest.raises(NarrationTooLong):
        clean_narration("a" * 101)


def test_unicode_counted_by_characters_not_bytes():
    ok = "₦" * 100  # 300 bytes, 100 characters
    assert clean_narration(ok) == ok
    with pytest.raises(NarrationTooLong):
        clean_narration("₦" * 101)


def test_length_is_measured_after_cleaning():
    assert clean_narration("a" * 100 + "   \n  ") == "a" * 100
    assert clean_narration(" " * 50 + "a" * 100 + " " * 50) == "a" * 100


@pytest.mark.parametrize("n", [2001, 100_000])
def test_raw_length_guard_rejects_before_cleaning(n):
    with pytest.raises(NarrationTooLong):
        clean_narration(" " * n)
    with pytest.raises(NoteTooLong):
        clean_note(" " * n)
