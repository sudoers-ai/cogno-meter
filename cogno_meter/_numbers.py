"""
cogno_meter._numbers — the one reader of a number that decides a limit or a charge.

Nothing goes wrong out loud when such a number is damaged. A comparison with NaN is always false, so
a ceiling of NaN is never reached; an infinite one is no ceiling; ``True`` is ``1``; a negative count
is a credit on the bill. So the number is read here first, and what is not one is refused.
"""

from __future__ import annotations

import math
from decimal import Decimal
from numbers import Real
from typing import Any


def usable_number(value: Any, field: str, *, signed: bool = False) -> Any:
    """``value`` when it is a finite number of zero or more (of either sign when ``signed``).

    Anything else raises ``ValueError``, which names the field and never repeats the value: NaN, an
    infinity, a negative, a boolean, a numeric string, an integer too large to be a measurement.
    ``None`` is refused as well: a measurement that is missing is not a zero, and whoever can do
    without it asks before calling. A ``Decimal`` comes back as a float, to be used beside floats."""
    usable = isinstance(value, (Real, Decimal)) and not isinstance(value, bool)
    try:
        usable = usable and math.isfinite(value) and (signed or value >= 0)
    except (ValueError, OverflowError):         # a signalling NaN; an integer beyond every float
        usable = False
    if not usable:
        raise ValueError(f"{field} is not a usable number")
    return float(value) if isinstance(value, Decimal) else value
