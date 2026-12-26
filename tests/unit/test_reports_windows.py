"""The stretch a figure was added up over is the one its header names."""

from datetime import date, datetime, timedelta, timezone

import pytest
from reports_world import DAY, NOW

from cogno_meter.ledger import SpendGroup
from cogno_meter.reports import (bucket_bounds, calendar_buckets, period_cutoff, period_label,
                                 resolve_cost_window, resolve_explicit_window, whole_history_note,
                                 with_empty_buckets)
from cogno_meter.reports.windows import is_yet_to_come


def window(period, **given):
    return resolve_cost_window(period, **{"now": NOW, "tz_name": "UTC", **given})


@pytest.mark.parametrize("asked, days, label", [
    (7, 7, "last 7 days"), (1, 1, "last 24 hours"), (0, 1, "last 24 hours"), (-3, 1, "last 24 hours"),
    ("30", 30, "last 30 days"), (None, 1, "last 24 hours"), ("ever", 1, "last 24 hours"),
    (float("nan"), 1, "last 24 hours"), (float("inf"), 1, "last 24 hours"), ("9" * 30, 36_525, None)])
def test_a_rolling_window_opens_where_its_label_says(asked, days, label):
    assert period_cutoff(asked, now=NOW) == NOW - days * DAY
    assert period_label(asked) == (label or f"last {days} days")


def test_the_whole_history_is_never_named_as_the_window_that_was_asked_for():
    assert whole_history_note(7, "no such read") == (
        "- Window: entire history, NOT the last 7 days requested — no such read.")


@pytest.mark.parametrize("period, first, last, label", [
    ("today", "2031-05-14", "2031-05-14", "today: 2031-05-14 (UTC)"),
    ("yesterday", "2031-05-13", "2031-05-13", "yesterday: 2031-05-13 (UTC)"),
    ("this_week", "2031-05-12", "2031-05-14", "this week (since Monday): 2031-05-12 → 2031-05-14 (UTC)"),
    (" This_Month ", "2031-05-01", "2031-05-14", "this month: 2031-05-01 → 2031-05-14 (UTC)"),
    ("last_7_days", "2031-05-08", "2031-05-14", "last 7 days: 2031-05-08 → 2031-05-14 (UTC)"),
    ("last_1_days", "2031-05-14", "2031-05-14", "last 1 day: 2031-05-14 (UTC)"),
    ("last_366_days", "2030-05-14", "2031-05-14", "last 366 days: 2030-05-14 → 2031-05-14 (UTC)")])
def test_a_named_window(period, first, last, label):
    found = window(period)
    assert (found.first_day.isoformat(), found.last_day.isoformat(), found.label) == (first, last, label)
    opens = datetime.fromisoformat(first).replace(tzinfo=timezone.utc).timestamp()
    assert found.since == opens
    assert found.until == (opens + DAY if period == "yesterday" else NOW)


@pytest.mark.parametrize("period", ["ever", "last_0_days", "last_367_days", "last__days", "last_-1_days", "all"])
def test_a_window_that_does_not_exist_is_none_and_never_everything(period):
    assert window(period) is None


@pytest.mark.parametrize("days, name", [(3, "last_3_days"), (1, "last_1_days"), (0, "last_7_days"), (None, "last_7_days"),
                                        ("x", "last_7_days"), (-1, "last_7_days"), (9_999, "last_366_days"),
                                        (366, "last_366_days")])
def test_a_request_that_names_no_window(days, name):
    assert window("", period_days=days).name == window(None, period_days=days).name == name
    assert (window("today").days, window("last_3_days").days) == (0, 3)
    assert window("today", period_days=days).name == "today"


def test_a_day_is_the_companys_day():
    late = datetime(2031, 5, 14, 1, tzinfo=timezone.utc).timestamp()
    there = window("today", now=late, tz_name="America/Sao_Paulo")
    assert there.first_day == date(2031, 5, 13)
    assert there.since == datetime(2031, 5, 13, 3, tzinfo=timezone.utc).timestamp()
    assert there.label == "today: 2031-05-13 (America/Sao_Paulo)"


def test_the_label_names_the_zone_that_was_used():
    # a zone_of that falls back to another zone: the header may not go on naming the one asked for
    from zoneinfo import ZoneInfo
    fallen = window("today", tz_name="Nowhere/Land", zone_of=lambda name: ZoneInfo("Asia/Tokyo"))
    assert fallen.tz_name == "Asia/Tokyo"
    assert window("today", tz_name="fixed", zone_of=lambda name: timezone.utc).tz_name == "fixed"
    with pytest.raises(ValueError):
        window("today", tz_name="Nowhere/Land")


def test_an_explicit_window():
    def explicit(start, end="", **given):
        return resolve_explicit_window(start, end, **{"now": NOW, "tz_name": "UTC", **given})

    two = explicit(" 2031-05-01 ", "2031-05-02")
    assert (two.until - two.since, two.days, two.name) == (2 * DAY, 2, "2031-05-01_2031-05-02")
    assert two.label == "last 2 days: 2031-05-01 → 2031-05-02 (UTC)"
    assert explicit("2031-05-01").last_day == date(2031, 5, 1)
    assert explicit("2031-05-14").until == NOW
    assert explicit("2030-05-14", "2031-05-14").days == 366
    for bad in (("2030-05-13", "2031-05-14"), ("2031-05-02", "2031-05-01"), ("2031-02-30", ""), ("", ""),
                ("20310501", ""), ("2031-W20-3", ""), ("01/05/2031", ""), ("9999-12-31", ""),
                ("2031-05-01", "soon")):
        assert explicit(*bad) is None, bad


def test_an_explicit_window_ends_today_and_not_after():
    def explicit(start, end, *, now=NOW, tz_name="UTC"):
        return resolve_explicit_window(start, end, now=now, tz_name=tz_name)

    month = explicit("2031-05-01", "2031-05-31")
    assert (month.last_day, month.days, month.until) == (date(2031, 5, 14), 14, NOW)
    assert (month.name, month.label) == ("2031-05-01_2031-05-14",
                                         "last 14 days: 2031-05-01 → 2031-05-14 (UTC)")
    assert calendar_buckets(month, "day")[0] == "2031-05-14" and len(calendar_buckets(month, "day")) == 14
    assert calendar_buckets(explicit("2031-05-01", "2031-07-31"), "month") == ["2031-05"]
    assert calendar_buckets(explicit("2031-05-12", "2031-06-30"), "week") == ["2031-W20"]
    # today is the company's: at 01:00 in UTC it is still the 13th there
    early = datetime(2031, 5, 14, 1, tzinfo=timezone.utc).timestamp()
    there = explicit("2031-05-10", "2031-05-14", now=early, tz_name="America/Sao_Paulo")
    assert (there.last_day, there.until) == (date(2031, 5, 13), early)
    # the days that were asked for are the ones counted against the longest window
    assert explicit("2031-05-01", "2032-04-30").last_day == date(2031, 5, 14)
    assert explicit("2031-05-01", "2032-05-01") is None


@pytest.mark.parametrize("days", [("2031-05-15", ""), ("2031-05-15", "2031-05-20"), ("2032-01-01", "2032-01-31")])
def test_a_window_that_has_not_come_yet_is_none(days):
    assert resolve_explicit_window(*days, now=NOW, tz_name="UTC") is None


@pytest.mark.parametrize("day, ahead", [("2031-05-13", False), ("2031-05-14", False), (" 2031-05-15 ", True),
                                        ("2032-01-01", True), ("soon", False), ("20310601", False), ("", False)])
def test_a_day_that_has_not_come_yet(day, ahead):
    assert is_yet_to_come(day, now=NOW, tz_name="UTC") is ahead


# ── buckets ───────────────────────────────────────────────────────────────────────────────
def test_the_buckets_of_a_window_newest_first():
    week = window("this_week")
    assert calendar_buckets(week, "day") == ["2031-05-14", "2031-05-13", "2031-05-12"]
    assert calendar_buckets(week, "week") == ["2031-W20"]
    months = resolve_explicit_window("2030-11-30", "2031-02-01", now=NOW, tz_name="UTC")
    assert calendar_buckets(months, "month") == ["2031-02", "2031-01", "2030-12", "2030-11"]
    turn = resolve_explicit_window("2030-12-29", "2031-01-01", now=NOW, tz_name="UTC")
    assert calendar_buckets(turn, "week") == ["2031-W01", "2030-W52"]
    assert calendar_buckets(week, "persona") == []


@pytest.mark.parametrize("cut", ["day", "week", "month"])
def test_the_buckets_add_up_to_the_window(cut):
    whole = resolve_explicit_window("2030-11-05", "2031-05-14", now=NOW, tz_name="America/New_York")
    bounds = [bucket_bounds(key, cut, whole) for key in reversed(calendar_buckets(whole, cut))]
    assert bounds[0][0] == whole.since and bounds[-1][1] == whole.until == NOW
    assert all(before[1] == after[0] for before, after in zip(bounds, bounds[1:]))


def test_a_cut_with_no_calendar_has_no_bounds():
    with pytest.raises(ValueError, match="granularity is not"):
        bucket_bounds("coach", "persona", window("today"))


def group(key):
    return SpendGroup(key=key, tokens=1, cost_brl=1.0, calls=1)


def test_a_day_with_no_spend_has_its_own_zero_line():
    shown, total = with_empty_buckets([group("2031-05-13")], "day", window("this_week"), cap=31)
    assert [(g.key, g.calls) for g in shown] == [("2031-05-14", 0), ("2031-05-13", 1), ("2031-05-12", 0)]
    assert total == 3
    shown, total = with_empty_buckets([group("2031-05-13")], "day", window("this_week"), cap=2)
    assert ([g.key for g in shown], total) == (["2031-05-14", "2031-05-13"], 3)
    assert with_empty_buckets([], "day", window("this_week"), cap=0) == ([], 3)


def test_nothing_is_filled_from_outside_the_calendar():
    outside = [group((date(2031, 5, 12) - timedelta(days=1)).isoformat())]
    assert with_empty_buckets(outside, "day", window("this_week"), cap=31) is None
    assert with_empty_buckets([group("coach")], "persona", window("this_week"), cap=31) is None
    assert with_empty_buckets([], "persona", window("this_week"), cap=31) is None
