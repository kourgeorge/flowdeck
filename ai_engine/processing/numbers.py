"""Shared number coercion for scores, prices and cost totals."""
import math
from typing import Any, Optional


def to_finite_float(value: Any) -> Optional[float]:
    """Return ``value`` as a finite float, else None.

    None, "", bool, NaN and +/-inf all give None (never 0): a NaN stored as a score or
    summed into a usage total poisons everything after it, so we refuse rather than guess.
    """
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return out if math.isfinite(out) else None
