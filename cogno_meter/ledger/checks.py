"""
cogno_meter.ledger.checks — what may enter a sum of money.

Every one of these returns nothing, or raises :class:`~cogno_meter.ledger.errors.LedgerRefused`.
One NaN in a ledger makes every total it is part of NaN, and ``spend >= ceiling`` is then False
forever; a negative count gives tokens back; a boolean is a 1 nobody meant. They are refused at
the door, by name, instead of being repaired: a repaired amount looks exactly like a real one.
"""

from __future__ import annotations

import math
from typing import Any

from cogno_meter.ledger.errors import LedgerRefused

#: The most one row can count (tokens, characters): what a 32-bit integer column holds.
MAX_COUNT = 2_147_483_647
#: The most a period total can advance by in one write: the integers a float still holds exactly.
MAX_TOTAL = 2 ** 53
#: The most one row can cost, in USD (or last, in minutes).
MAX_AMOUNT = 1_000_000.0
#: The most a period total can advance by in one write, in either currency.
MAX_TOTAL_AMOUNT = 1_000_000_000_000.0
#: The most one unit of the price book's currency can be worth in the other.
MAX_RATE = 1_000_000.0
#: The last instant a row can carry (epoch SECONDS). It leaves a day of room below the end of the
#: calendar, so the same instant exists in every time zone — and milliseconds land far above it.
MAX_INSTANT = 253_402_214_400.0


def check_number(value: Any, field: str, *, most: float) -> None:
    """A real number in ``[0, most]``. Not a boolean, not text, not NaN, not infinite."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise LedgerRefused("not_a_number", field)
    if isinstance(value, float) and not math.isfinite(value):
        raise LedgerRefused("not_finite", field)
    if value < 0:
        raise LedgerRefused("negative", field)
    if value > most:                 # an int of any length compares without being converted
        raise LedgerRefused("too_large", field)


def check_summable(value: Any, field: str) -> None:
    """What no ledger adds up or charges, the unchecked one included: an amount that is not a finite
    number of zero or more. It has no upper limit, and a fraction of a token is taken."""
    check_number(value, field, most=math.inf)


def check_count(value: Any, field: str, *, most: int = MAX_COUNT) -> None:
    """A whole number in ``[0, most]``."""
    if isinstance(value, float) and math.isfinite(value):
        raise LedgerRefused("not_whole", field)
    check_number(value, field, most=most)


def check_positive(value: Any, field: str, *, most: float) -> None:
    """:func:`check_number`, and not zero."""
    check_number(value, field, most=most)
    if not value:
        raise LedgerRefused("not_positive", field)


def check_instant(value: Any, field: str) -> None:
    """A finite number of epoch seconds. Below zero is an instant like any other: a window can open
    before the epoch. NaN is not one, and every comparison with it is False — a filter by it lets
    everything through, or nothing."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise LedgerRefused("not_a_number", field)
    if isinstance(value, float) and not math.isfinite(value):
        raise LedgerRefused("not_finite", field)


def check_company(value: Any, field: str = "tenant_id") -> None:
    """A company is named. A blank one is nobody's, and nobody's rows are never read either."""
    if not isinstance(value, str) or not value.strip():
        raise LedgerRefused("company_missing", field)


def check_identity(value: Any, field: str = "identity_id") -> None:
    """A person is named, or the argument is left out. Blank would mean every row that belongs to
    no person, which is not what somebody whose id came out empty was asking for."""
    if value is not None and (not isinstance(value, str) or not value.strip()):
        raise LedgerRefused("identity_missing", field)


def check_period(value: Any, field: str = "period") -> None:
    """A period is named. A row in the blank one is in no bill anybody will ever ask for."""
    if not isinstance(value, str) or not value.strip():
        raise LedgerRefused("period_missing", field)


def check_text(value: Any, field: str) -> None:
    """Text, blank or not. A name that is not text cannot be priced, or sorted beside one that is."""
    if not isinstance(value, str):
        raise LedgerRefused("not_text", field)


def check_usage_id(value: Any, field: str = "usage_id") -> None:
    """Usage is named, so that it is counted once."""
    if not isinstance(value, str) or not value.strip():
        raise LedgerRefused("usage_id_missing", field)


def check_switch(value: Any, field: str) -> None:
    """A switch is the literal ``True`` or ``False``. ``"false"`` is a true value in Python."""
    if not isinstance(value, bool):
        raise LedgerRefused("not_a_switch", field)


def names(values: Any, field: str) -> "frozenset[str]":
    """``values`` as a set of names. One string is refused: it would become a set of letters, and
    a filter over letters filters nothing."""
    if isinstance(values, (str, bytes)):
        raise LedgerRefused("not_a_collection", field)
    try:
        found = frozenset(values)
    except TypeError:
        found = frozenset((None,))
    if not all(isinstance(name, str) for name in found):
        raise LedgerRefused("not_a_collection", field)
    return found
