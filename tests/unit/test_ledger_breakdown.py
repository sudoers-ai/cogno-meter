"""A window of the ledger, cut: the buckets, the order, and parts that add up to the whole."""

from __future__ import annotations

import math
from datetime import datetime, timezone

import pytest

from cogno_meter.ledger import (
    SPEND_GRANULARITIES,
    LedgerRefused,
    LedgerRules,
    RoomRules,
    SpendBreakdown,
    SpendGroup,
    StageRules,
    StageUsage,
    UsageEvent,
    breakdown_events,
    spend_order_key,
)

RULES = LedgerRules(
    unstamped_rate=1.0,
    stages=StageRules(system={"speech"}, conversation={"answer"}, conversation_prefixes=("hand:",)),
    rooms=RoomRules(is_room_line=lambda sid, _company: sid.startswith("room/"),
                    room_of=lambda sid: sid.split("/")[1] if sid.startswith("room/") else None))


def at(*when) -> float:
    return datetime(*when, tzinfo=timezone.utc).timestamp()


def row(tokens=1, cost=1.0, when=None, **changes) -> UsageEvent:
    base = dict(tenant_id="bakery-one", period="2031-05", stage="answer", model="m1",
                modality="llm", tokens_in=tokens, tokens_out=0, total_tokens=tokens,
                provider_cost_usd=cost, identity_id="rosa", session_id="s1",
                created_at=at(2031, 5, 7) if when is None else when, fx_usd_brl=1.0)
    return UsageEvent(**{**base, **changes})


def cut(rows, granularity, limit=99, **more):
    return breakdown_events(rows, granularity, rules=RULES, limit=limit, **more)


def keys(got):
    return [g.key for g in got.groups]


def test_a_message_is_the_rows_that_share_one_instant():
    one, two = at(2031, 5, 7, 9), at(2031, 5, 7, 10)
    got = cut([row(3, when=one), row(4, when=one, persona_id="host"), row(5, when=two),
               row(6, when=one, identity_id="ivo"), row(7, 0.5, session_id="")], "message")
    assert [(g.key, g.at, g.identity_id, g.session_id, g.tokens, g.calls, g.persona_id)
            for g in got.groups] == [
        ("", two, "rosa", "s1", 5, 1, ""), ("", one, "ivo", "s1", 6, 1, ""),
        ("", one, "rosa", "s1", 7, 2, "host")]
    assert (got.loose_tokens, got.loose_cost_brl, got.loose_calls) == (7, 0.5, 1)
    assert (got.tokens, got.cost_brl, got.calls, got.group_count) == (25, 4.5, 5, 3)


def test_a_day_is_the_day_of_the_zone_asked_for():
    rows = [row(1, when=at(2031, 5, 7, 23)), row(2, when=at(2031, 5, 8, 1))]
    assert keys(cut(rows, "day")) == ["2031-05-08", "2031-05-07"]
    assert keys(cut(rows, "day", tz_name="America/New_York")) == ["2031-05-07"]
    assert keys(cut(rows, "day", tz_name="Asia/Tokyo")) == ["2031-05-08"]


def test_a_line_carries_its_first_instant():
    rows = [row(when=at(2031, 5, 7, hour)) for hour in (9, 8, 10)]
    assert [g.at for g in cut(rows, "day").groups] == [at(2031, 5, 7, 8)]


def test_weeks_are_iso_and_time_is_newest_first():
    rows = [row(when=at(2030, 12, 30)), row(when=at(2031, 1, 1)), row(when=at(2030, 12, 29)),
            row(when=at(2031, 5, 7))]
    assert keys(cut(rows, "week")) == ["2031-W19", "2031-W01", "2030-W52"]
    assert keys(cut(rows, "month")) == ["2031-05", "2031-01", "2030-12"]
    assert [g.calls for g in cut(rows, "week").groups] == [1, 2, 1]


@pytest.mark.parametrize("granularity, column", [("session", "session_id"), ("model", "model"),
                                                 ("user", "identity_id"),
                                                 ("group_member", "identity_id")])
def test_a_column_cut_is_costliest_first(granularity, column):
    rows = [row(1, 1.0, **{column: "low"}), row(1, 9.0, **{column: "high"}),
            row(1, 3.0, **{column: "mid"}), row(1, 1.0, **{column: "low"})]
    got = cut(rows, granularity)
    assert [(g.key, g.cost_brl, g.calls, g.turns) for g in got.groups] == [
        ("high", 9.0, 1, None), ("mid", 3.0, 1, None), ("low", 2.0, 2, None)]


def test_a_tie_is_broken_the_same_way_every_time():
    rows = [row(1, 2.0, model="b"), row(1, 2.0, model="a"), row(8, 2.0, model="z")]
    assert keys(cut(rows, "model")) == keys(cut(rows[::-1], "model")) == ["z", "a", "b"]
    # Below a billionth the difference is only the order the rows were added in.
    by_cost = spend_order_key("model")
    assert by_cost(SpendGroup("a", 1, 0.1 + 0.2, 1)) == by_cost(SpendGroup("a", 1, 0.3, 1))
    assert by_cost(SpendGroup("a", 1, 0.3 + 4e-10, 1)) == by_cost(SpendGroup("a", 1, 0.3, 1))
    assert by_cost(SpendGroup("a", 1, 0.3 + 4e-9, 1)) < by_cost(SpendGroup("a", 1, 0.3, 1))


def test_a_persona_or_the_stage_that_had_none():
    rows = [row(cost=4.0, persona_id="host"), row(cost=3.0), row(cost=2.0, stage="hand:oven"),
            row(cost=1.0, stage="speech")]
    got = cut(rows, "persona")
    assert [(g.key, g.cost_brl) for g in got.groups] == [
        ("\x1fconv", 5.0), ("host", 4.0), ("\x1fspeech", 1.0)]


def test_a_room_counts_turns_and_not_rows():
    one = at(2031, 5, 7, 9)
    rows = [row(session_id="room/oven/rosa", when=one),
            row(session_id="room/oven/rosa", when=one, stage="hand:x"),
            row(session_id="room/oven/ivo", when=one, identity_id="ivo"),
            row(session_id="room/oven/rosa", when=one + 5, stage="speech"),
            row(session_id="room/yard/rosa", when=one, stage="speech")]
    got = cut(rows, "group")
    assert [(g.key, g.calls, g.turns) for g in got.groups] == [("oven", 4, 2), ("yard", 1, 0)]


def test_two_people_at_one_instant_are_two_turns():
    same = dict(session_id="room/oven/all")
    rows = [row(**same), row(identity_id="ivo", **same), row(identity_id="", **same),
            row(identity_id=None, **same)]
    assert [(g.calls, g.turns) for g in cut(rows, "group").groups] == [(4, 3)]


def test_a_column_nobody_filled_is_a_blank_line():
    empty = row(identity_id=None, persona_id=None, session_id="s1")
    for granularity in ("user", "group_member", "group"):
        assert keys(cut([empty, row(identity_id="", session_id="s2")], granularity)) == [""]
    assert cut([empty], "message").groups[0].persona_id == ""


def test_the_models_of_a_line_add_up_to_it():
    rows = [row(5, 2.0, model="big"), row(1, 3.0, model="small"), row(2, 0.5, model="big"),
            row(9, 1.0, model="big", session_id="s2")]
    top = cut(rows, "session", limit=1, by_model=True)
    assert top.group_count == 2 and keys(top) == ["s1"]
    parts = top.groups[0].by_model
    assert [(p.key, p.tokens, p.cost_brl, p.calls) for p in parts] == [
        ("small", 1, 3.0, 1), ("big", 7, 2.5, 2)]
    assert sum(p.cost_brl for p in parts) == top.groups[0].cost_brl
    assert cut(rows, "session").groups[0].by_model == ()
    assert cut(rows, "message", by_model=True).groups[0].by_model == ()


def test_the_total_is_added_up_apart_from_what_is_shown():
    rows = [row(n, n / 4, model=f"m{n}") for n in range(1, 6)]
    got = cut(rows, "model", limit=2)
    assert keys(got) == ["m5", "m4"]
    assert (got.group_count, got.tokens, got.cost_brl, got.calls) == (5, 15, 3.75, 5)
    assert cut(rows, "model", limit=-3).groups == () == cut(rows, "model", limit=0).groups


@pytest.mark.parametrize("granularity", SPEND_GRANULARITIES)
def test_every_cut_of_the_same_rows_has_the_same_total(granularity):
    rows = [row(n, n / 8, when=at(2031, 5, 1 + n), session_id=f"room/r{n % 3}/x" if n % 2 else "",
                persona_id="host" if n % 4 else "") for n in range(1, 12)]
    got = cut(rows, granularity)
    assert (got.tokens, got.cost_brl, got.calls) == (66, 8.25, 11)
    assert sum(g.tokens for g in got.groups) + got.loose_tokens == 66
    assert sum(g.cost_brl for g in got.groups) + got.loose_cost_brl == 8.25
    assert sum(g.calls for g in got.groups) + got.loose_calls == 11
    empty = cut([], granularity)
    assert (empty.groups, empty.group_count, empty.tokens, empty.cost_brl) == ((), 0, 0, 0)


@pytest.mark.parametrize("wrong, field", [({"total_tokens": math.nan}, "total_tokens"),
                                          ({"created_at": -4.0}, "created_at"),
                                          ({"created_at": math.nan}, "created_at"),
                                          ({"provider_cost_usd": -1.0}, "provider_cost_usd")],
                         ids=["tokens", "before", "nan-instant", "cost"])
def test_a_row_that_is_no_amount_spoils_no_report(wrong, field):
    with pytest.raises(LedgerRefused) as caught:
        cut([row(), row(**wrong)], "model")
    assert caught.value.field == field


def test_a_row_with_no_instant_still_counts():
    got = cut([row(4, created_at=None), row(5)], "day")
    assert (got.tokens, keys(got)) == (9, ["2031-05-07", "1970-01-01"])


def test_taken_as_given_the_rows_and_the_limit_go_in():
    given = LedgerRules(unstamped_rate=1.0, unchecked=True)
    got = breakdown_events([row(0.5), row(4, model="m2", created_at=-1.0)], "model", rules=given,
                           limit=True)
    assert (got.tokens, got.group_count, len(got.groups)) == (4.5, 2, 1)
    for bad in (-3, math.nan, True):
        with pytest.raises(LedgerRefused) as caught:
            breakdown_events([row(3), row(bad)], "model", rules=given, limit=5)
        assert caught.value.field == "total_tokens"


def test_what_a_line_does_not_say_is_zero_and_not_counted():
    line = SpendGroup("a", 1, 2.0, 3)
    assert (line.at, line.identity_id, line.by_model, line.turns) == (0.0, "", (), None)
    whole = SpendBreakdown("model", (line,), 1, 1, 2.0, 3)
    assert (whole.loose_tokens, whole.loose_cost_brl, whole.loose_calls) == (0, 0.0, 0)
    stage = StageUsage(stage="answer", model="m1", count=1, total_tokens=1, provider_cost_usd=1.0)
    assert (stage.is_lean, stage.provider_cost_brl, stage.tokens_in, stage.tokens_out) == (
        False, 0.0, 0, 0)


def test_an_unknown_cut_is_refused_without_repeating_it():
    with pytest.raises(LedgerRefused) as caught:
        cut([], "by the hour please")
    assert caught.value.code == "unknown_granularity" and "hour" not in str(caught.value)
