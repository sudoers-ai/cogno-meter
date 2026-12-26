"""Strict readers for the numbers a ceiling or a charge is decided on.

A comparison with NaN is always false, ``True`` is ``1`` and ``"9" >= 5`` raises, so a number of
the wrong kind either lets a turn through or breaks it. Everything the guard compares goes through
these two readers first. ``None`` stays ``None`` ("not stated", "not measured"); it never becomes
zero. What is there and is not a usable number raises :class:`UnreadableValue`, which names the
field and never repeats the value.

``lenient=True`` accepts what ``float()``/``int()`` accept (a numeric string, a boolean, a negative)
and reads the rest as not stated. NaN and infinity are refused in BOTH modes: neither is a limit.
"""

from __future__ import annotations

import math
from decimal import Decimal
from typing import Any, Optional

#: The largest count a strict reader takes. Past it the number is damage, not usage.
MAX_COUNT = 10**18


class UnreadableValue(ValueError):
    """A value is present and is not a number a money decision can use. ``field`` names it."""

    def __init__(self, field: str) -> None:
        self.field = field
        super().__init__(f"{field} is not a usable number")


def read_amount(raw: Any, field: str, *, lenient: bool = False) -> Optional[float]:
    """``raw`` as an amount of money or a factor: ``None``, or a finite float (``>= 0`` when strict)."""
    if raw is None:
        return None
    if lenient is not True and (isinstance(raw, bool) or not isinstance(raw, (int, float, Decimal))):
        raise UnreadableValue(field)
    try:
        value = float(raw)
    except OverflowError:
        raise UnreadableValue(field) from None
    except (TypeError, ValueError):
        if lenient is True:
            return None
        raise UnreadableValue(field) from None
    if not math.isfinite(value) or (value < 0 and lenient is not True):
        raise UnreadableValue(field)
    return value


def read_whole(raw: Any, field: str) -> int:
    """``raw`` as a whole number of either sign. ``None`` is not one: the caller has no default."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float, Decimal)):
        raise UnreadableValue(field)
    try:
        value = int(raw)
    except (ValueError, OverflowError):          # NaN, infinity
        raise UnreadableValue(field) from None
    if value != raw or abs(value) > MAX_COUNT:
        raise UnreadableValue(field)
    return value


def read_count(raw: Any, field: str, *, lenient: bool = False) -> Optional[int]:
    """``raw`` as a count: ``None``, or a whole number (``>= 0`` when strict)."""
    if raw is None:
        return None
    if lenient is True:
        if not raw and (isinstance(raw, bool) or not isinstance(raw, (int, float, Decimal))):
            return None                          # "", False, an empty list: nobody stated a zero
        try:
            return int(raw)
        except (TypeError, ValueError, OverflowError):
            raise UnreadableValue(field) from None
    value = read_whole(raw, field)
    if value < 0:
        raise UnreadableValue(field)
    return value


def named_set(values: Any, field: str) -> "frozenset[str]":
    """``values`` as a set of names. One bare string is refused: it would become its letters."""
    if isinstance(values, (str, bytes)):
        raise TypeError(f"{field} takes a collection of names, not one string")
    return frozenset(values)
