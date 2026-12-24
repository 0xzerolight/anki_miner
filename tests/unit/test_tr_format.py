"""Tests for anki_miner.utils.i18n."""

import pytest

from anki_miner.utils.i18n import stop_once, tr_format


def test_single_placeholder() -> None:
    assert tr_format("Hello %1!", "world") == "Hello world!"


def test_multiple_placeholders() -> None:
    assert tr_format("Step %1: %2", "parse", 3) == "Step parse: 3"


def test_no_collision_percent10() -> None:
    """The regex pass must not confuse %10 with %1 followed by '0'."""
    args = ("a", "b", "c", "d", "e", "f", "g", "h", "i", "j")
    result = tr_format("%1 %10", *args)
    assert result == "a j"


def test_placeholder_with_no_arg_left_untouched() -> None:
    result = tr_format("Value: %1 Extra: %2", "only_one")
    assert result == "Value: only_one Extra: %2"


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("Is Anki running?", "Failed a: Is Anki running?"),
        ("It is gone.", "Failed a: It is gone."),
        ("ValueError: boom", "Failed a: ValueError: boom."),
    ],
)
def test_stop_once_never_adds_a_second_stop(reason: str, expected: str) -> None:
    assert tr_format(stop_once("Failed %1: %2.", reason), "a", reason) == expected
