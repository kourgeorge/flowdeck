"""Shared number coercion for scores, prices and cost totals."""
import math
from typing import Any, Optional


def to_finite_float(value: Any) -> Optional[float]:
    """Return ``value`` as a finite float, else None.

    None, "", bool, NaN and +/-inf all give None (never 0): a NaN stored as a score or
    summed into a usage total poisons everything after it, so we refuse rather than guess.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str) and value == "":
        return None
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return out if math.isfinite(out) else None


def to_positive_price(value: Any) -> Optional[float]:
    """Return ``value`` as a usable price (finite and > 0), else None.

    Built on to_finite_float, so a bool is not a price and inf is refused too: a vendor
    returning inf would otherwise flow into change percents and cached quotes.
    """
    out = to_finite_float(value)
    return out if out is not None and out > 0 else None
