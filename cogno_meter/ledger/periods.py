"""
cogno_meter.ledger.periods — which month a call is billed in.

A period is a UTC calendar month, ``YYYY-MM``. ``now`` exists so the UTC part can be asserted: a
machine that runs in another zone would otherwise move the last hours of every month into the
wrong invoice, and nothing about the string would show it.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from cogno_meter.ledger.errors import LedgerRefused


def _utc(now: Optional[datetime]) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise LedgerRefused("naive_time", "now")
    return now.astimezone(timezone.utc)


def current_period(*, now: Optional[datetime] = None) -> str:
    """The period ``now`` falls in."""
    return _utc(now).strftime("%Y-%m")


def previous_period(*, now: Optional[datetime] = None) -> str:
    """The last CLOSED period — the one that may be charged.

    Charging the open period would charge a month that is still accruing, and the exactly-once
    marker would then keep everything used afterwards from ever being billed."""
    return (_utc(now).replace(day=1) - timedelta(days=1)).strftime("%Y-%m")
