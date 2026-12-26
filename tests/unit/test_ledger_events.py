"""One call to a model as a priced row: extraction, pricing, conversion, and filing."""

from __future__ import annotations

import math
from dataclasses import fields
from types import SimpleNamespace

import pytest

from cogno_meter import Modality, PriceBook
from cogno_meter.ledger import (
    LedgerRefused,
    LedgerRules,
    UsageEvent,
    absorbed_by_platform,
    brl,
    check_event,
    events_by_stage,
    events_from_context,
    price_event,
    usage_from_context,
)

RULES = LedgerRules(unstamped_rate=4.0)
AS_GIVEN = LedgerRules(unstamped_rate=4.0, unchecked=True)
BOOK = PriceBook.from_mapping({
    "llm": {"cloud:big": {"input": 3.0, "output": 12.0, "cached_input": 1.0},
            "ollama:_default": {"input": 0.0, "output": 0.0}},
    "embedding": {"cloud:vec": 0.5}, "stt": {"cloud:ear": 0.006}, "tts": {"cloud:mouth": 20.0}})


def call(stage="answer", model="cloud:big", tokens_in=0, tokens_out=0, embedding_tokens=0, **more):
    return SimpleNamespace(stage=stage, model=model, tokens_in=tokens_in, tokens_out=tokens_out,
                           embedding_tokens=embedding_tokens, **more)


def turn(*calls):
    return SimpleNamespace(stage_metrics=list(calls))


def row(**changes) -> UsageEvent:
    base = dict(tenant_id="bakery-one", period="2031-05", stage="answer", model="cloud:big",
                modality="llm", tokens_in=1_000_000, tokens_out=500_000, total_tokens=1_500_000)
    return UsageEvent(**{**base, **changes})


def refused(call_, *args, **kwargs) -> "tuple[str, str]":
    with pytest.raises(LedgerRefused) as caught:
        call_(*args, **kwargs)
    return caught.value.code, caught.value.field


def rows_of(ctx, **changes):
    kwargs = dict(tenant_id="bakery-one", period="2031-05", book=BOOK, rules=RULES,
                  embedding_model="cloud:vec")
    return events_by_stage(ctx, **{**kwargs, **changes})


# ── from a turn ───────────────────────────────────────────────────────────────────────────
def test_each_stage_gives_its_own_rows_priced_and_in_order():
    ctx = turn(call(tokens_in=2_000_000, tokens_out=1_000_000, embedding_tokens=4_000_000),
               call(stage="idle"), call(stage=None, model=None, tokens_out=9))
    first, idle, last = rows_of(ctx, identity_id="rosa", session_id="s-7", is_lean=True)
    assert [(e.modality, e.model, e.tokens_in, e.tokens_out, e.total_tokens) for e in first] == [
        ("llm", "cloud:big", 2_000_000, 1_000_000, 3_000_000),
        ("embedding", "cloud:vec", 4_000_000, 0, 4_000_000)]
    assert [e.provider_cost_usd for e in first] == [2 * 3.0 + 12.0, 2.0]
    assert {(e.tenant_id, e.period, e.stage, e.identity_id, e.session_id, e.is_lean)
            for e in first} == {("bakery-one", "2031-05", "answer", "rosa", "s-7", True)}
    assert idle == []
    assert [(e.stage, e.model) for e in last] == [("unknown", "unknown")]
    assert events_from_context(ctx, tenant_id="bakery-one", period="2031-05", book=BOOK,
                               rules=RULES, embedding_model="cloud:vec", identity_id="rosa",
                               session_id="s-7", is_lean=True) == [*first, *last]


def test_a_row_is_a_handover_only_when_it_was_said():
    ctx = turn(call(tokens_in=5, embedding_tokens=5))
    flat = events_from_context(ctx, tenant_id="bakery-one", period="2031-05", book=BOOK,
                               rules=RULES, embedding_model="cloud:vec")
    assert [e.is_lean for e in [*rows_of(ctx)[0], *flat]] == [False] * 4


def test_the_cache_lowers_the_cost_and_not_the_count():
    (plain,), (cached,) = rows_of(turn(call(tokens_in=1_000_000),
                                       call(tokens_in=1_000_000, cached_tokens=400_000)))
    assert (cached.total_tokens, cached.cached_tokens) == (plain.total_tokens, 400_000)
    assert plain.provider_cost_usd == 3.0
    assert cached.provider_cost_usd == pytest.approx(0.6 * 3.0 + 0.4 * 1.0)


@pytest.mark.parametrize("said", [0, None, -50])
def test_a_cache_nobody_measured_is_charged_in_full(said):
    ((got,),) = rows_of(turn(call(tokens_in=1_000_000, cached_tokens=said)))
    assert (got.cached_tokens, got.provider_cost_usd) == (0, 3.0)


def test_the_records_are_the_same_calls():
    ctx = turn(call(tokens_in=5, tokens_out=6, embedding_tokens=7, cached_tokens=2), call(),
               call(model="", tokens_in=1), call(tokens_out=9))
    got = usage_from_context(ctx, embedding_model="cloud:vec", rules=RULES)
    assert [(r.modality, r.model, r.tokens_in, r.tokens_out, r.cached_tokens) for r in got] == [
        (Modality.LLM, "cloud:big", 5, 6, 2), (Modality.EMBEDDING, "cloud:vec", 7, 0, 0),
        (Modality.LLM, "unknown", 1, 0, 0), (Modality.LLM, "cloud:big", 0, 9, 0)]


@pytest.mark.parametrize("wrong, code", [
    ({"tokens_in": math.nan}, "not_finite"), ({"tokens_out": -4}, "negative"),
    ({"embedding_tokens": True}, "not_a_number"), ({"tokens_in": 10 ** 12}, "too_large"),
    ({"tokens_in": 3, "tokens_out": None}, "not_a_number"),
    ({"tokens_in": None, "tokens_out": 3}, "not_a_number"),
    ({"tokens_in": 3, "cached_tokens": True}, "not_whole"),
    ({"tokens_in": 3, "cached_tokens": math.nan}, "not_whole"),
    ({"tokens_in": 3, "model": 12}, "not_text"),
], ids=lambda v: v if isinstance(v, str) else "-".join(v))
def test_a_measurement_that_is_no_count_refuses_the_turn(wrong, code):
    ctx = turn(call(tokens_in=1), call(**wrong))
    assert refused(rows_of, ctx)[0] == code
    assert refused(usage_from_context, ctx, embedding_model="cloud:vec", rules=RULES)[0] == code


def test_a_stage_nobody_measured_is_skipped():
    assert rows_of(turn(call(tokens_in=None, tokens_out=None, embedding_tokens=None))) == [[]]
    # Nobody embedded anything: that is not half a measurement of the call.
    ((got,),) = rows_of(turn(call(tokens_in=3, tokens_out=0, embedding_tokens=None)))
    assert got.total_tokens == 3


NO_AMOUNT = pytest.mark.parametrize("bad, code", [
    (-10, "negative"), (math.nan, "not_finite"), (math.inf, "not_finite"), (True, "not_a_number"),
    ("7", "not_a_number")], ids=["negative", "nan", "inf", "true", "text"])


@NO_AMOUNT
@pytest.mark.parametrize("column", ["tokens_in", "tokens_out", "embedding_tokens"])
def test_taken_as_given_a_count_is_still_a_count(column, bad, code):
    for rules in (RULES, AS_GIVEN):
        assert refused(rows_of, turn(call(**{column: bad})), rules=rules) == (code, column)
        assert refused(usage_from_context, turn(call(**{column: bad})), embedding_model="v",
                       rules=rules) == (code, column)


def test_taken_as_given_a_count_can_be_any_size():
    ((got,),) = rows_of(turn(call(tokens_in=2 ** 60, tokens_out=0.5)), rules=AS_GIVEN)
    assert got.total_tokens == 2 ** 60 + 0.5


# ── the row ───────────────────────────────────────────────────────────────────────────────
def test_the_row_is_built_positionally_and_the_order_is_a_contract():
    assert [f.name for f in fields(UsageEvent)] == [
        "tenant_id", "period", "stage", "model", "modality", "tokens_in", "tokens_out",
        "total_tokens", "provider_cost_usd", "identity_id", "session_id", "created_at", "chars",
        "audio_minutes", "fx_usd_brl", "is_lean", "cached_tokens", "turn_failed", "persona_id",
        "key_origin", "skills", "usage_id"]


def test_what_a_row_does_not_say_is_not_recorded_and_costs_nothing():
    """0 in ``created_at`` and in ``fx_usd_brl`` is what makes the store and the meter stamp them."""
    bare = UsageEvent("bakery-one", "2031-05", "answer", "cloud:big", "llm", 1, 2, 3)
    assert [getattr(bare, f.name) for f in fields(UsageEvent)[8:]] == [
        0.0, "", "", 0.0, 0, 0.0, 0.0, False, 0, False, "", None, "", ""]


@pytest.mark.parametrize("column", ["tokens_in", "tokens_out", "total_tokens", "cached_tokens",
                                    "chars"])
def test_every_count_of_a_row_is_checked(column):
    for value, code in ((math.nan, "not_finite"), (-1, "negative"), (True, "not_a_number"),
                        (1.5, "not_whole"), (2 ** 31, "too_large")):
        assert refused(check_event, row(**{column: value})) == (code, column)


@pytest.mark.parametrize("column, over", [("provider_cost_usd", 1_000_001), ("fx_usd_brl", 1e7),
                                          ("audio_minutes", 1e7), ("created_at", 1.9e12)])
def test_every_amount_of_a_row_is_checked(column, over):
    for value, code in ((math.nan, "not_finite"), (math.inf, "not_finite"), (-0.5, "negative"),
                        (True, "not_a_number"), (over, "too_large")):
        assert refused(check_event, row(**{column: value})) == (code, column)


@pytest.mark.parametrize("column, code", [("tenant_id", "company_missing"),
                                          ("period", "period_missing"), ("stage", "not_text"),
                                          ("model", "not_text")])
def test_a_row_says_whose_it_is_and_what_ran(column, code):
    assert refused(check_event, row(**{column: None})) == (code, column)
    assert check_event(row()) is None
    assert check_event(row(created_at=None, stage="", model="")) is None


# ── pricing ───────────────────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("changes, cost", [
    ({}, 3.0 + 6.0),
    ({"modality": "LLM", "cached_tokens": 1_000_000}, 1.0 + 6.0),
    ({"modality": "embedding", "model": "cloud:vec"}, 0.5),
    ({"modality": "stt", "model": "cloud:ear", "audio_minutes": 10.0}, 0.06),
    ({"modality": "tts", "model": "cloud:mouth", "chars": 500_000}, 10.0),
    ({"modality": "tool_call", "provider_cost_usd": 0.03}, 0.03),
    ({"modality": "tool_call", "provider_cost_usd": 0}, 0.0),
    ({"modality": "message", "provider_cost_usd": 0.5}, 0.0),
], ids=["llm", "cached", "embedding", "stt", "tts", "tool-call", "free-tool-call", "message"])
def test_each_modality_is_priced_by_what_it_is_charged_for(changes, cost):
    assert price_event(row(**changes), BOOK, RULES) == pytest.approx(cost)


@pytest.mark.parametrize("modality", ["image", "", None, "llm "])
def test_a_modality_nobody_priced_is_refused_and_never_free(modality):
    assert refused(price_event, row(modality=modality), BOOK, RULES) == (
        "unknown_modality", "modality")


def test_free_is_a_decision_by_name_or_the_named_shortcut():
    listed = LedgerRules(unstamped_rate=4.0, free_modalities={"image"})
    assert price_event(row(modality="Image"), BOOK, listed) == 0.0
    assert refused(price_event, row(modality="video"), BOOK, listed)[0] == "unknown_modality"
    anything = LedgerRules(unstamped_rate=4.0, unknown_modality_is_free=True)
    assert price_event(row(modality="video"), BOOK, anything) == 0.0


@pytest.mark.parametrize("rate, code", [(math.nan, "not_finite"), (-3.0, "negative")],
                         ids=["nan", "refund"])
def test_a_price_that_is_no_amount_is_refused(rate, code):
    """No book is built with such a rate, and the rates of one that was are a plain dict."""
    with pytest.raises(ValueError):
        PriceBook.from_mapping({"llm": {"cloud:big": {"input": rate, "output": 0.0}}})
    spoiled = PriceBook.from_mapping({"llm": {"cloud:big": {"input": 1.0, "output": 0.0}}})
    spoiled.rates["llm"]["cloud:big"]["input"] = rate
    for rules in (RULES, AS_GIVEN):
        assert refused(price_event, row(), spoiled, rules) == (code, "provider_cost_usd")
        assert refused(rows_of, turn(call(tokens_in=1)), rules=rules, book=spoiled) == (
            code, "provider_cost_usd")


@NO_AMOUNT
@pytest.mark.parametrize("column", ["tokens_in", "total_tokens", "chars", "audio_minutes"])
def test_a_row_taken_as_given_is_priced_by_real_counts(column, bad, code):
    for rules in (RULES, AS_GIVEN):
        assert refused(price_event, row(**{column: bad}), BOOK, rules) == (code, column)


def test_a_call_with_its_own_price_cannot_bring_a_negative_one():
    minus = row(modality="tool_call", provider_cost_usd=-1.0)
    assert refused(price_event, minus, BOOK, RULES) == ("negative", "provider_cost_usd")
    assert price_event(minus, BOOK, AS_GIVEN) == 0.0
    assert price_event(row(modality="tool_call", provider_cost_usd=None), BOOK, AS_GIVEN) == 0.0
    for bad in (math.nan, math.inf, True):
        paid = row(modality="tool_call", provider_cost_usd=bad)
        assert refused(price_event, paid, BOOK, AS_GIVEN)[1] == "provider_cost_usd"


# ── the conversion ────────────────────────────────────────────────────────────────────────
def test_a_row_converts_at_its_own_rate_and_only_then_at_the_named_one():
    assert brl(row(provider_cost_usd=2.0, fx_usd_brl=5.5), RULES) == 11.0
    assert brl(row(provider_cost_usd=2.0), RULES) == 8.0
    assert brl(SimpleNamespace(provider_cost_usd=2.0, fx_usd_brl=None), RULES) == 8.0


@pytest.mark.parametrize("changes, field", [
    ({"provider_cost_usd": math.nan}, "provider_cost_usd"), ({"fx_usd_brl": math.nan}, "fx_usd_brl"),
    ({"fx_usd_brl": -5.0}, "fx_usd_brl"), ({"provider_cost_usd": True}, "provider_cost_usd")],
    ids=["nan-cost", "nan-rate", "negative-rate", "true-cost"])
def test_a_row_that_would_spoil_the_sum_is_refused_on_the_way_out_too(changes, field):
    for rules in (RULES, AS_GIVEN):
        assert refused(brl, row(**changes), rules)[1] == field
    assert brl(row(provider_cost_usd=2e6, fx_usd_brl=2.0), AS_GIVEN) == 4e6    # any size, as given


# ── filing under the platform ─────────────────────────────────────────────────────────────
def test_a_row_the_platform_pays_moves_and_keeps_whose_it_was():
    mine, theirs = row(identity_id="rosa"), row(tenant_id="platform", identity_id="kept")
    got = absorbed_by_platform([mine, theirs], platform_tenant="platform")
    assert got == [mine, theirs] and got[0] is mine
    assert (mine.tenant_id, mine.identity_id) == ("platform", "bakery-one")
    assert (theirs.tenant_id, theirs.identity_id) == ("platform", "kept")
    absorbed_by_platform([mine], platform_tenant="platform")
    assert (mine.tenant_id, mine.identity_id) == ("platform", "bakery-one")


def test_a_platform_with_no_name_takes_nothing():
    mine = row()
    assert refused(absorbed_by_platform, [mine], platform_tenant=" ") == (
        "company_missing", "platform_tenant")
    assert mine.tenant_id == "bakery-one"
