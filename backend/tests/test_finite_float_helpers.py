"""The four local float helpers now delegate to to_finite_float(); pin their edge cases."""
import math
from decimal import Decimal

import pytest

from ai_engine.tradingagents.agents.utils.valuation.statements import _safe_float as stmt_safe
from data_layer.vendors.quote import _safe_float as quote_safe, _safe_int, _yq_coerce
from data_layer.vendors.yahoo_query import _coerce_float
from models.schemas import _sanitize_float

BAD = [None, "", "nan", "inf", "-inf", "abc", float("nan"), float("inf"), float("-inf"), 10**400, object()]


@pytest.mark.parametrize("fn", [stmt_safe, quote_safe, _sanitize_float, _coerce_float, _yq_coerce])
def test_bad_values_give_none(fn):
    for v in BAD:
        assert fn(v) is None


@pytest.mark.parametrize("fn", [stmt_safe, quote_safe, _sanitize_float, _coerce_float, _yq_coerce])
def test_good_values(fn):
    assert fn(3) == 3.0
    assert fn("2.5") == 2.5
    assert fn(Decimal("1.5")) == 1.5


def test_bool_behaviour_kept():
    assert stmt_safe(True) == 1.0
    assert quote_safe(True) == 1.0
    assert _sanitize_float(False) == 0.0
    assert _coerce_float(True) is None  # yahoo_query always refused bools


def test_quote_default_and_int():
    assert quote_safe(float("nan"), 7.0) == 7.0
    assert quote_safe("x", default=1.0) == 1.0
    assert _safe_int("12.9") == 12
    assert _safe_int(float("inf")) is None


def test_yq_coerce_raw_and_nan():
    assert _yq_coerce({"raw": 4}) == 4.0
    assert _yq_coerce({"raw": float("nan")}) is None
    assert _yq_coerce({"fmt": "4"}) is None


def test_coerce_float_dict():
    assert _coerce_float({"raw": "2"}) == 2.0
    assert _coerce_float({"raw": float("nan")}) is None
    assert not math.isnan(_coerce_float({"value": 1}))
