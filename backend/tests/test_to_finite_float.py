import pandas as pd

from ai_engine.processing.numbers import to_finite_float


def test_to_finite_float_rejects_unusable_values():
    for bad in (None, "", pd.NA, True, False, float("nan"), float("inf"), float("-inf"), "nan", "abc", {}):
        assert to_finite_float(bad) is None


def test_to_finite_float_accepts_numbers():
    assert to_finite_float("1.5") == 1.5
    assert to_finite_float(2) == 2.0
    assert to_finite_float(0) == 0.0


def test_usage_total_stays_finite_with_one_nan_cost():
    from services.usage_service import _as_float

    costs = [1.0, float("nan"), 2.5, float("inf")]
    assert sum(_as_float(c) or 0.0 for c in costs) == 3.5
