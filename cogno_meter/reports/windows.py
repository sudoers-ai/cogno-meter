"""
cogno_meter.reports.windows — the stretch of time a report adds up, and the name it goes by.

One rule holds this module together: the label of a window is built from the SAME values its rows are
filtered by. A figure under a header that names another window looks right, and is wrong by whatever the
two differ in.

Two kinds of window live here. A rolling one (:func:`period_label`, :func:`period_cutoff`) goes back N
times 24 hours from an instant. A calendar one (:class:`CostWindow`) is made of whole days in one time
zone, because a report cut by day must not open with a sliver of an eighth day.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, tzinfo
from typing import Any, Callable, Optional, Sequence

from cogno_meter.ledger.breakdown import SpendGroup
from cogno_meter.ledger.rules import strict_zone
from cogno_meter.reports._text import text_of, whole

ZoneOf = Callable[[str], tzinfo]

_DAY_S = 86_400.0
#: The longest rolling window, in days: a century, as in the ledger's own daily readers.
MAX_ROLLING_DAYS = 36_525

#: The windows a request can name. "The last N days" is ``last_<N>_days``, up to :data:`MAX_WINDOW_DAYS`.
COST_WINDOWS: "tuple[str, ...]" = ("today", "yesterday", "this_week", "this_month",
                                   "last_7_days", "last_30_days")
#: The window of a request that names none.
DEFAULT_COST_WINDOW = "last_7_days"
#: The longest calendar window, in days.
MAX_WINDOW_DAYS = 366

#: How a header writes the windows that have a name of their own.
WINDOW_NAMES: "dict[str, str]" = {"today": "today", "yesterday": "yesterday",
                                  "this_week": "this week (since Monday)", "this_month": "this month"}


# ── a rolling window ──────────────────────────────────────────────────────────────────────
def clamp_days(period_days: Any) -> int:
    """``period_days`` as a number of days from 1 to :data:`MAX_ROLLING_DAYS`. What is not a number is 1:
    the smallest window, never the whole ledger under a window's name."""
    return min(max(1, whole(period_days) or 1), MAX_ROLLING_DAYS)


def period_label(period_days: Any) -> str:
    """The name of the rolling window, for the header of its figure."""
    days = clamp_days(period_days)
    return "last 24 hours" if days == 1 else f"last {days} days"


def period_cutoff(period_days: Any, *, now: float) -> float:
    """The epoch second the window of :func:`period_label` opens at, counted back from ``now``."""
    return now - clamp_days(period_days) * _DAY_S


def whole_history_note(period_days: Any, reason: str) -> str:
    """The line of a report that added up the whole ledger although a window was asked for. It names
    both: what it added up, and what was asked for and not applied."""
    return f"- Window: entire history, NOT the {period_label(period_days)} requested — {reason}."


# ── a calendar window ─────────────────────────────────────────────────────────────────────
@dataclass(frozen=True)
class CostWindow:
    """``[since, until)`` in epoch seconds, and the calendar days it spans in the zone ``tz_name``."""

    name: str
    since: float
    until: float
    first_day: date
    last_day: date
    tz_name: str
    days: int = 0

    @property
    def label(self) -> str:
        human = WINDOW_NAMES.get(self.name) or f"last {self.days} day{'s' if self.days != 1 else ''}"
        span = (self.first_day.isoformat() if self.first_day == self.last_day
                else f"{self.first_day.isoformat()} → {self.last_day.isoformat()}")
        return f"{human}: {span} ({self.tz_name})"


def _midnight(day: date, tz: tzinfo) -> float:
    return datetime(day.year, day.month, day.day, tzinfo=tz).timestamp()


def _today(now: float, tz: tzinfo) -> date:
    return datetime.fromtimestamp(now, tz).date()


def _zone_name(tz: tzinfo, asked: str) -> str:
    """The name of the zone that was used, which is not the one asked for when the caller's ``zone_of``
    falls back to another."""
    return getattr(tz, "key", None) or asked


def resolve_cost_window(period: str, *, now: float, tz_name: str, period_days: Any = None,
                        zone_of: ZoneOf = strict_zone) -> "Optional[CostWindow]":
    """The window ``period`` names, measured at ``now`` in ``tz_name``.

    A blank ``period`` is the last ``period_days`` calendar days, today included, up to
    :data:`MAX_WINDOW_DAYS`, or :data:`DEFAULT_COST_WINDOW` when that is not a number above zero. A name
    that is not one of the windows is ``None``, never "everything": the caller says which ones exist."""
    tz = zone_of(tz_name)
    today = _today(now, tz)
    name = str(period or "").strip().lower()
    if not name:
        asked = whole(period_days) or 0
        name = f"last_{min(asked, MAX_WINDOW_DAYS)}_days" if asked > 0 else DEFAULT_COST_WINDOW
    days, first, last, until = 0, today, today, now
    if name == "yesterday":
        first = last = today - timedelta(days=1)
        until = _midnight(today, tz)
    elif name == "this_week":
        first = today - timedelta(days=today.weekday())
    elif name == "this_month":
        first = today.replace(day=1)
    elif name != "today":
        rolling = re.fullmatch(r"last_(\d{1,3})_days", name)
        days = int(rolling.group(1)) if rolling else 0
        if not 1 <= days <= MAX_WINDOW_DAYS:
            return None
        first = today - timedelta(days=days - 1)
    return CostWindow(name=name, since=_midnight(first, tz), until=until, first_day=first,
                      last_day=last, tz_name=_zone_name(tz, tz_name), days=days)


_ISO_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _day(text: str) -> date:
    if not _ISO_DAY.fullmatch(text):        # later Pythons read other spellings of a date too
        raise ValueError
    return date.fromisoformat(text)


def resolve_explicit_window(date_from: str, date_to: str, *, now: float, tz_name: str,
                            zone_of: ZoneOf = strict_zone) -> "Optional[CostWindow]":
    """The window between two ``YYYY-MM-DD`` days, both included. A blank ``date_to`` is ``date_from``.

    The window ends today, the day it is at ``now`` in that zone, however late ``date_to`` is: a day that
    has not come yet would read as a day with nothing spent. ``None`` when a day cannot be read, they are
    the wrong way round, they are more than :data:`MAX_WINDOW_DAYS` apart, or none of them has come yet."""
    tz = zone_of(tz_name)
    try:
        first = _day(text_of(date_from))
        last = _day(text_of(date_to)) if text_of(date_to) else first
        if not 1 <= (last - first).days + 1 <= MAX_WINDOW_DAYS:
            return None
        last = min(last, _today(now, tz))
        if last < first:
            return None
        since = _midnight(first, tz)
        until = min(_midnight(last + timedelta(days=1), tz), now)
    except (ValueError, OverflowError):
        return None
    return CostWindow(name=f"{first.isoformat()}_{last.isoformat()}", since=since, until=until,
                      first_day=first, last_day=last, tz_name=_zone_name(tz, tz_name),
                      days=(last - first).days + 1)


def is_yet_to_come(day: str, *, now: float, tz_name: str, zone_of: ZoneOf = strict_zone) -> bool:
    """Whether ``day`` is a ``YYYY-MM-DD`` day after today."""
    try:
        return _day(text_of(day)) > _today(now, zone_of(tz_name))
    except ValueError:
        return False


# ── the days, weeks and months of a window ────────────────────────────────────────────────
def calendar_buckets(window: CostWindow, granularity: str) -> "list[str]":
    """Every ``day``, ISO ``week`` or ``month`` of the window, newest first, written as the ledger writes
    its keys. Any other cut has no closed list to fill from: ``[]``."""
    if granularity == "month":
        months: "list[str]" = []
        year, month = window.last_day.year, window.last_day.month
        while (year, month) >= (window.first_day.year, window.first_day.month):
            months.append(f"{year:04d}-{month:02d}")
            year, month = (year, month - 1) if month > 1 else (year - 1, 12)
        return months
    if granularity not in ("day", "week"):
        return []
    span = range((window.last_day - window.first_day).days + 1)
    days = [window.last_day - timedelta(days=i) for i in span]
    if granularity == "day":
        return [day.isoformat() for day in days]
    return list(dict.fromkeys(day.strftime("%G-W%V") for day in days))


def bucket_bounds(key: str, granularity: str, window: CostWindow, *,
                  zone_of: ZoneOf = strict_zone) -> "tuple[float, float]":
    """``[since, until)`` of one bucket, clipped to the window, so that the buckets add up to it."""
    tz = zone_of(window.tz_name)
    if granularity == "day":
        first = date.fromisoformat(key)
        after = first + timedelta(days=1)
    elif granularity == "week":
        year, week = key.split("-W")
        first = date.fromisocalendar(int(year), int(week), 1)
        after = first + timedelta(days=7)
    elif granularity == "month":
        year, month = key.split("-")
        first = date(int(year), int(month), 1)
        after = date(first.year + first.month // 12, first.month % 12 + 1, 1)
    else:
        raise ValueError("granularity is not a day, a week or a month")
    return max(_midnight(first, tz), window.since), min(_midnight(after, tz), window.until)


def with_empty_buckets(groups: "Sequence[SpendGroup]", granularity: str, window: CostWindow, *,
                       cap: int) -> "Optional[tuple[list[SpendGroup], int]]":
    """The ``cap`` newest buckets of the window, a zero line where nothing was spent, and how many the
    window has. ``None`` when there is nothing to fill from: another cut, or a key outside the calendar.

    A day the report leaves out has to be guessed by whoever reads it; a zero line says it. ``groups`` are
    the ``cap`` newest buckets with spend, so none of those shown is missing one."""
    keys = calendar_buckets(window, granularity)
    by_key = {g.key: g for g in groups}
    if not keys or set(by_key) - set(keys):
        return None
    shown = [by_key.get(key) or SpendGroup(key=key, tokens=0, cost_brl=0.0, calls=0)
             for key in keys[:max(0, cap)]]
    return shown, len(keys)
