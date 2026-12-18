"""_round_or_none, parse_daily_closes and cost_facts.number keep their behavior on
top of the shared to_finite_float / to_positive_price helpers (T-541)."""
import math

import pytest

from ai_engine.price_series import parse_daily_closes
from data_layer.vendors.yfinance_quotes import _round_or_none
from services.cost_facts import number


@pytest.mark.parametrize("val", [None, "", float("nan"), float("inf"), float("-inf"), "abc", object()])
def test_round_or_none_refuses_missing_and_non_finite(val):
    assert _round_or_none(val) is None


def test_round_or_none_rounds_finite_values():
    assert _round_or_none(1.23456) == 1.23
    assert _round_or_none("2.5") == 2.5
    assert _round_or_none(-3.14159, 3) == -3.142
    assert _round_or_none(0) == 0


def test_parse_daily_closes_drops_bad_rows():
    raw = "\n".join([
        "# annotated vendor csv",
        "Date,Close",
        "2024-01-05,101.5",
        "2024-01-02,100",
        "2024-01-03,nan",
        "2024-01-04,inf",
        "2024-01-08,",
        "2024-01-09,-5",
        "2024-01-10,0",
        "not-a-date,99",
        "2024-01-11,abc",
    ])
    assert parse_daily_closes(raw) == [
        {"Date": "2024-01-02", "Close": 100.0},
        {"Date": "2024-01-05", "Close": 101.5},
    ]


def test_parse_daily_closes_lowercase_headers_and_short_row():
    raw = "date,close\n2024-02-01,10\n2024-02-02\n"
    assert parse_daily_closes(raw) == [{"Date": "2024-02-01", "Close": 10.0}]


@pytest.mark.parametrize("val", [None, "", "abc", float("nan"), float("inf"), -1, -0.5])
def test_cost_number_gives_zero_for_bad_or_negative(val):
    out = number(val)
    assert out == 0.0 and math.isfinite(out)


def test_cost_number_keeps_valid_values():
    assert number(0) == 0.0
    assert number("12.5") == 12.5
    assert number(3) == 3.0


def test_bool_is_not_a_number():
    # The one intended change: True used to become 1.0 by plain float().
    assert _round_or_none(True) is None
    assert number(True) == 0.0
