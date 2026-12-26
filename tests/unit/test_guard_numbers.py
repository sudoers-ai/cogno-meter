"""The strict number readers: what is not a usable number never becomes one, nor zero."""

from decimal import Decimal

import pytest

from cogno_meter.guard._numbers import (MAX_COUNT, UnreadableValue, named_set, read_amount,
                                        read_count, read_whole)

NAN, INF = float("nan"), float("inf")
NOT_NUMBERS = [NAN, INF, -INF, -1, True, False, "3", "", "secret", [], {}, 10**400, Decimal("NaN"),
               Decimal("sNaN"), Decimal("Infinity"), 1j]
IDS = ["nan", "inf", "minus-inf", "negative", "true", "false", "digits", "blank", "text", "list",
       "dict", "huge", "dec-nan", "dec-snan", "dec-inf", "complex"]


@pytest.mark.parametrize("raw", NOT_NUMBERS, ids=IDS)
def test_a_strict_reader_refuses_what_is_not_a_number(raw):
    for reader in (read_amount, read_count):
        with pytest.raises(UnreadableValue) as caught:
            reader(raw, "daily spend")
        assert caught.value.field == "daily spend"


def test_the_error_names_the_field_and_never_the_value():
    with pytest.raises(UnreadableValue) as caught:
        read_amount("secret", "daily spend")
    assert str(caught.value) == "daily spend is not a usable number"
    assert "secret" not in repr(caught.value) and caught.value.__context__ is None


def test_none_is_not_measured_and_stays_none():
    assert read_amount(None, "x") is None and read_count(None, "x") is None
    assert read_amount(None, "x", lenient=True) is None
    assert read_count(None, "x", lenient=True) is None


def test_numbers_are_read_as_they_are():
    assert read_amount(0, "x") == 0.0 and read_amount(Decimal("2.5"), "x") == 2.5
    assert read_count(7, "x") == 7 and read_count(7.0, "x") == 7 and read_count(Decimal(7), "x") == 7
    assert read_whole(-3, "x") == -3
    assert isinstance(read_amount(2, "x"), float) and isinstance(read_count(2.0, "x"), int)


def test_a_count_is_whole_and_bounded():
    assert read_count(MAX_COUNT, "x") == MAX_COUNT
    for raw in (MAX_COUNT + 1, 7.5, Decimal("7.5")):
        with pytest.raises(UnreadableValue):
            read_count(raw, "x")
    with pytest.raises(UnreadableValue):
        read_whole(-MAX_COUNT - 1, "x")
    with pytest.raises(UnreadableValue):
        read_whole(None, "x")


def test_the_lenient_reading_takes_text_and_reads_the_rest_as_not_set():
    assert read_amount("12.5", "x", lenient=True) == 12.5
    assert read_amount(-2, "x", lenient=True) == -2.0
    assert read_amount(True, "x", lenient=True) == 1.0
    assert read_amount("abc", "x", lenient=True) is None
    assert read_amount([], "x", lenient=True) is None
    assert read_count("900", "x", lenient=True) == 900
    assert read_count("0", "x", lenient=True) == read_count(0.0, "x", lenient=True) == 0


@pytest.mark.parametrize("raw", ["", False, [], {}], ids=["blank", "false", "list", "dict"])
def test_what_states_no_number_is_not_a_count_of_zero(raw):
    assert read_count(raw, "x", lenient=True) is None


@pytest.mark.parametrize("raw", [NAN, INF, -INF, 10**400], ids=["nan", "inf", "minus-inf", "huge"])
def test_nan_and_infinity_are_refused_even_leniently(raw):
    with pytest.raises(UnreadableValue):
        read_amount(raw, "x", lenient=True)


@pytest.mark.parametrize("raw", ["abc", NAN, INF, [1]], ids=["text", "nan", "inf", "list"])
def test_an_unreadable_lenient_count_is_an_error_not_zero(raw):
    with pytest.raises(UnreadableValue):
        read_count(raw, "x", lenient=True)


def test_only_the_literal_true_makes_a_reader_lenient():
    for flag in (1, "yes"):
        with pytest.raises(UnreadableValue):
            read_amount("3", "x", lenient=flag)
        with pytest.raises(UnreadableValue):
            read_count("3", "x", lenient=flag)


def test_one_string_is_not_a_set_of_names():
    assert named_set(["a", "b"], "exempt") == {"a", "b"}
    for bare in ("acme", b"acme"):
        with pytest.raises(TypeError, match="exempt"):
            named_set(bare, "exempt")


def test_the_largest_count_is_a_count():
    assert read_whole(10**18, "x") == MAX_COUNT == 10**18
    for past in (10**18 + 1, -10**18 - 1):
        with pytest.raises(UnreadableValue):
            read_whole(past, "x")
