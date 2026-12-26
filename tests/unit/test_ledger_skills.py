"""What each skill cost: the split, the buckets, and that every row is counted once."""

from __future__ import annotations

import math
import random

import pytest

from cogno_meter.ledger import (
    SKILL_KEY_CONVERSATION,
    SKILL_KEY_SEP,
    LedgerRefused,
    LedgerRules,
    StageRules,
    ToolOfferStat,
    TurnTools,
    UsageEvent,
    skill_cost_breakdown,
    skill_offer_stats,
    skills_in_key,
    tool_offer_stats,
    turn_skill_key,
    turn_tools_from_trace,
)

RULES = LedgerRules(unstamped_rate=2.0, stages=StageRules(
    maintenance={"night_sweep"}, conversation={"answer"}, conversation_prefixes=("review_",)))
BOTH = "ovens" + SKILL_KEY_SEP + "stock"
SKILLS = {"heat_oven": "ovens", "cool_oven": "ovens", "count_flour": "stock"}


def skill_of(tool: str) -> str:
    return SKILLS.get(tool, tool)


def row(tokens=10, cost=1.0, skills="", when=100.0, **changes) -> UsageEvent:
    base = dict(tenant_id="bakery-one", period="2031-05", stage="answer", model="m1",
                modality="llm", tokens_in=tokens, tokens_out=0, total_tokens=tokens,
                provider_cost_usd=cost, identity_id="rosa", session_id="s1", created_at=when,
                fx_usd_brl=1.0, skills=skills)
    return UsageEvent(**{**base, **changes})


def split(*rows, **window):
    return skill_cost_breakdown(rows, tenant_id="bakery-one", rules=RULES, **window)


# ── the key ───────────────────────────────────────────────────────────────────────────────
def test_a_key_is_the_skills_once_each_and_sorted():
    assert turn_skill_key(["count_flour", "heat_oven", "cool_oven"], skill_of=skill_of) == BOTH
    assert skills_in_key(BOTH) == ("ovens", "stock")
    assert turn_skill_key(["unlisted"], skill_of=skill_of) == "unlisted"


def test_no_tool_is_a_fact_and_no_key_is_not():
    for none in ([], [""]):
        assert turn_skill_key(none, skill_of=skill_of) == SKILL_KEY_CONVERSATION != ""
    assert skills_in_key(SKILL_KEY_CONVERSATION) == skills_in_key("") == ()


# ── the split ─────────────────────────────────────────────────────────────────────────────
def test_two_skills_share_each_row_evenly():
    got = split(row(9, 1.0, BOTH), row(1, 0.5, BOTH), row(4, 2.0, "stock", when=200.0))
    assert [(s.skill, s.tokens, s.cost_brl, s.turns) for s in got.by_skill] == [
        ("stock", 9.0, 2.75, 2), ("ovens", 5.0, 0.75, 1)]


def test_each_leftover_has_its_own_line():
    got = split(row(1, 1.0, SKILL_KEY_CONVERSATION), row(2, 2.0, stage="night_sweep"),
                row(4, 4.0), row(8, 8.0, stage="review_tone", when=101.0),
                row(16, 16.0, stage="speech"), row(32, 32.0, stage="speech", session_id=""),
                row(64, 64.0, stage="night_sweep", session_id="", skills="ovens"))
    assert got.by_skill == ()
    assert [(b.skill, b.tokens, b.cost_brl, b.turns) for b in (
        got.conversation, got.memory, got.unattributed, got.system)] == [
        ("conversation", 1, 1.0, 1), ("memory", 66, 66.0, 1), ("unattributed", 12, 12.0, 2),
        ("system", 48, 48.0, 1)]
    assert (got.total_tokens, got.total_cost_brl) == (127, 127.0)


def test_a_turn_is_one_person_in_one_session_at_one_instant():
    one = row(1, skills="ovens")
    assert split(one, row(2, skills="ovens")).by_skill[0].turns == 1
    for other in (dict(identity_id="ivo"), dict(session_id="s2"), dict(when=101.0)):
        assert split(one, row(2, skills="ovens", **other)).by_skill[0].turns == 2
    blank, unfilled = dict(identity_id="", session_id=""), dict(identity_id=None, session_id=None)
    assert split(row(1, skills="ovens", **blank),
                 row(1, skills="ovens", **unfilled)).by_skill[0].turns == 1


def test_a_row_with_no_instant_is_before_any():
    assert split(row(when=None)).total_tokens == 10
    assert split(row(when=None), since=0.5).total_tokens == 0


def test_every_row_is_counted_once_whatever_it_is():
    rnd = random.Random(20310507)
    for _ in range(200):
        rows = [row(rnd.randint(0, 9999), rnd.random() / 7,
                    rnd.choice(["", SKILL_KEY_CONVERSATION, "ovens", BOTH, "a\x1fb\x1fc"]),
                    when=float(rnd.randint(0, 5)), fx_usd_brl=rnd.choice([0.0, 5.1]),
                    session_id=rnd.choice(["", "s1", "s2"]),
                    stage=rnd.choice(["answer", "night_sweep", "speech", "review_x"]))
                for _ in range(rnd.randint(0, 30))]
        got = split(*rows)
        lines = [*got.by_skill, got.conversation, got.memory, got.unattributed, got.system]
        assert got.total_tokens == sum(r.total_tokens for r in rows)
        assert sum(x.tokens for x in lines) == pytest.approx(got.total_tokens)
        assert sum(x.cost_brl for x in lines) == pytest.approx(got.total_cost_brl)
        assert got.total_cost_brl == pytest.approx(
            sum(r.provider_cost_usd * (r.fx_usd_brl or 2.0) for r in rows))


def test_the_window_is_one_company_one_period_and_since():
    rows = [row(1, skills="ovens"), row(2, skills="ovens", tenant_id="florist-two"),
            row(4, skills="ovens", period="2031-04"), row(8, skills="ovens", when=99.9)]
    assert split(*rows, period="2031-05", since=100.0).total_tokens == 1
    assert split(*rows).total_tokens == 13


@pytest.mark.parametrize("wrong, field", [({"tenant_id": ""}, "tenant_id"),
                                          ({"period": ""}, "period"), ({"since": math.nan}, "since")],
                         ids=["company", "period", "since"])
def test_a_filter_that_filters_nothing_is_refused(wrong, field):
    with pytest.raises(LedgerRefused) as caught:
        skill_cost_breakdown([row()], **{"tenant_id": "bakery-one", "rules": RULES, **wrong})
    assert caught.value.field == field


@pytest.mark.parametrize("wrong", [{"total_tokens": -1}, {"created_at": math.nan},
                                   {"provider_cost_usd": math.inf}], ids=lambda v: "-".join(v))
def test_a_row_that_is_no_amount_is_refused(wrong):
    with pytest.raises(LedgerRefused) as caught:
        split(row(), row(**wrong))
    assert caught.value.field in wrong
    # It is only read when it is in the window: somebody else's row is never even looked at.
    assert split(row(), row(**wrong, tenant_id="florist-two")).total_tokens == 10


def test_taken_as_given_the_row_goes_in():
    given = LedgerRules(unstamped_rate=2.0, unchecked=True)
    got = skill_cost_breakdown([row(4, created_at=-1.0)], tenant_id="bakery-one", rules=given)
    assert got.total_tokens == 4
    assert skill_cost_breakdown([row(4, tenant_id="")], tenant_id="", period="",
                                rules=given).total_tokens == 0
    for bad in (-4, math.nan, True):
        with pytest.raises(LedgerRefused) as caught:
            skill_cost_breakdown([row(4), row(bad)], tenant_id="bakery-one", rules=given)
        assert caught.value.field == "total_tokens"


# ── offered against used ──────────────────────────────────────────────────────────────────
TURNS = [
    TurnTools(offered=["heat_oven", "cool_oven", "count_flour"], used=["heat_oven", "heat_oven"],
              desc_chars={"heat_oven": 90, "cool_oven": 30}),
    TurnTools(offered=["heat_oven", ""], used=[], desc_chars={"heat_oven": 70}),
    TurnTools(offered=None, used=["count_flour"]),
]


def test_a_tool_is_counted_by_turn():
    assert tool_offer_stats(TURNS, skill_of=skill_of) == (
        ToolOfferStat("heat_oven", "ovens", 2, 1, 90),
        ToolOfferStat("count_flour", "stock", 1, 1, None),
        ToolOfferStat("cool_oven", "ovens", 1, 0, 30))


def test_a_skill_is_counted_once_a_turn_and_its_size_is_an_average():
    got = skill_offer_stats(TURNS, skill_of=skill_of)
    assert [(s.skill, s.offered, s.used, s.desc_chars_avg) for s in got] == [
        ("ovens", 2, 1, 60.0), ("stock", 1, 1, None)]


def test_a_tool_can_be_offered_only_used_only_or_neither():
    turns = [TurnTools(offered=["a"], used=["b"], desc_chars={"c": 0})]
    assert [(s.tool, s.offered, s.used, s.desc_chars)
            for s in tool_offer_stats(turns, skill_of=str)] == [
        ("a", 1, 0, None), ("b", 0, 1, None), ("c", 0, 0, 0)]
    assert [(s.skill, s.offered, s.used, s.desc_chars_avg)
            for s in skill_offer_stats(turns, skill_of=str)] == [
        ("a", 1, 0, None), ("b", 0, 1, None), ("c", 0, 0, 0.0)]


def test_a_size_that_was_not_measured_is_not_zero():
    turns = [TurnTools(offered=["heat_oven"], desc_chars={"heat_oven": size})
             for size in (math.nan, -5, True, "9", None)]
    assert tool_offer_stats(turns, skill_of=skill_of)[0].desc_chars is None
    assert skill_offer_stats(turns, skill_of=skill_of)[0].desc_chars_avg is None


def test_a_stored_turn_is_read_back():
    trace = {"steps": {"tools_offered": ["heat_oven", 7, ""], "tools": [
        {"tool": "heat_oven"}, {"tool": None}, "noise"],
        "tools_desc_chars": {"heat_oven": 90.0, "x": math.nan, "y": True, "": 4, "z": -1}}}
    got = turn_tools_from_trace(trace, block="steps")
    assert got == TurnTools(offered=["heat_oven", "7"], used=["heat_oven"],
                            desc_chars={"heat_oven": 90})


@pytest.mark.parametrize("trace", [None, {}, {"steps": None}, {"steps": 4}, ["steps"],
                                   {"other": {"tools_offered": ["a"]}}])
def test_what_is_not_there_stays_unknown(trace):
    assert turn_tools_from_trace(trace, block="steps") == TurnTools(offered=[], used=[],
                                                                    desc_chars=None)
