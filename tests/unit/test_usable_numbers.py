"""A number that decides a limit or a charge is a number, or nothing is decided.

Each of these used to have an answer: NaN is never over a ceiling, an infinite one is no ceiling,
``True`` is one token, and a negative count takes tokens off the bill.
"""

from __future__ import annotations

from dataclasses import replace
from decimal import Decimal

import pytest

from cogno_meter import (
    BudgetInputs,
    BudgetReason,
    Modality,
    Plan,
    PriceBook,
    UsageRecord,
    compute_bill,
    evaluate_budget,
    meter,
    total_billable_tokens,
    total_provider_cost_usd,
)

BAD = {"nan": float("nan"), "infinite": float("inf"), "minus infinite": float("-inf"), "negative": -1,
       "a little negative": -0.01, "true": True, "false": False, "text": "7", "decimal nan": Decimal("nan"),
       "signalling nan": Decimal("snan"), "beyond every float": 10 ** 400, "a list": [7]}
bad = pytest.mark.parametrize("value", BAD.values(), ids=BAD)
MODEL = "openai:gpt-4o-mini"
PLAN = Plan("Team", 1_000, 2.0, 30.0)


def refuses(field):
    return pytest.raises(ValueError, match=f"^{field} is not a usable number$")


@bad
@pytest.mark.parametrize("field", ["tenant_daily_budget", "tenant_daily_spend", "identity_daily_budget",
                                   "identity_daily_spend", "monthly_token_limit", "monthly_tokens_used",
                                   "overage_price", "call_limit"])
def test_no_ceiling_is_decided_on_a_damaged_number(field, value):
    """Whichever layer would have answered first, and whether or not the ceiling beside it is set."""
    for stated in ({}, {"tenant_daily_budget": 10.0, "tenant_daily_spend": 99.0, "monthly_token_limit": 5}):
        with refuses(field):
            evaluate_budget(BudgetInputs(**{**stated, field: value}))


@pytest.mark.parametrize("ceiling,measured", [("tenant_daily_budget", "tenant_daily_spend"),
                                              ("identity_daily_budget", "identity_daily_spend"),
                                              ("monthly_token_limit", "monthly_tokens_used")])
def test_a_measurement_that_is_missing_is_not_a_zero(ceiling, measured):
    with refuses(measured):
        evaluate_budget(BudgetInputs(**{ceiling: 10, measured: None}))
    for unset in ({}, {ceiling: 0}):                                # nothing to compare it with
        assert not evaluate_budget(BudgetInputs(**{**unset, measured: None})).blocked


@pytest.mark.parametrize("field", ["monthly_token_limit", "overage_price"])
def test_the_terms_of_the_plan_are_always_stated(field):
    with refuses(field):
        evaluate_budget(replace(BudgetInputs(), **{field: None}))


def test_a_decimal_is_a_number_like_any_other():
    """What a database answers for a money column."""
    spent = BudgetInputs(tenant_daily_budget=Decimal("10.00"), tenant_daily_spend=8.5)
    assert evaluate_budget(spent).warnings == ["tenant_daily_budget:80pct"]
    assert evaluate_budget(replace(spent, tenant_daily_spend=Decimal(10))).reason is BudgetReason.TENANT_DAILY


@pytest.mark.parametrize("value", [*BAD.values(), None], ids=[*BAD, "missing"])
def test_no_bill_is_made_of_a_damaged_number(value):
    whole = {"billable_tokens": 3_000_000, "provider_cost_usd": 1.0}
    for field in whole:
        with refuses(field):
            compute_bill(plan=PLAN, book=PriceBook(), **{**whole, field: value})
    for field in ("monthly_token_limit", "overage_price", "base_price"):
        with refuses(field):
            compute_bill(plan=replace(PLAN, **{field: value}), book=PriceBook(), **whole)
    book = PriceBook()
    book.usd_brl_rate = value
    with refuses("usd_brl_rate"):
        compute_bill(plan=PLAN, book=book, **whole)


def test_a_total_too_large_to_write_is_not_a_total():
    with refuses("total"):
        compute_bill(plan=replace(PLAN, overage_price=1e300), billable_tokens=10 ** 300,
                     provider_cost_usd=0.0, book=PriceBook())


@bad
@pytest.mark.parametrize("modality,field", [
    (Modality.LLM, "tokens_in"), (Modality.LLM, "tokens_out"), (Modality.EMBEDDING, "tokens_in"),
    (Modality.EMBEDDING, "tokens_out"), (Modality.STT, "chars"), (Modality.TTS, "chars")])
def test_a_damaged_record_takes_nothing_off_the_others(modality, field, value):
    records = [UsageRecord(Modality.LLM, MODEL, tokens_in=5_000),
               UsageRecord(modality, MODEL, **{field: value})]
    with refuses(field):
        total_billable_tokens(records, PriceBook())
    with refuses(field):
        meter(records, plan=PLAN, book=PriceBook())


@bad
def test_a_provider_cost_is_not_made_of_one_either(value):
    book = PriceBook()
    for record, field in ((UsageRecord(Modality.LLM, MODEL, tokens_in=value), "tokens_in"),
                          (UsageRecord(Modality.LLM, MODEL, tokens_out=value), "tokens_out"),
                          (UsageRecord(Modality.EMBEDDING, MODEL, tokens_in=value), "tokens_in"),
                          (UsageRecord(Modality.TTS, MODEL, chars=value), "chars"),
                          (UsageRecord(Modality.STT, MODEL, minutes=value), "minutes")):
        with refuses(field):
            total_provider_cost_usd([record], book)
    for call, field in ((lambda: book.llm_cost_usd(MODEL, value, 0), "tokens_in"),
                        (lambda: book.llm_cost_usd(MODEL, 0, value), "tokens_out"),
                        (lambda: book.embedding_cost_usd(MODEL, value), "tokens")):
        with refuses(field):
            call()


@pytest.mark.parametrize("value", [float("nan"), float("inf"), True, "7"], ids=str)
def test_the_cached_part_of_a_prompt_is_a_number_too(value):
    record = UsageRecord(Modality.LLM, MODEL, tokens_in=1_000, cached_tokens=value)
    with refuses("cached_tokens"):
        PriceBook().usage_cost_usd(record)


def test_a_field_left_blank_counts_nothing():
    """It is not of the record's modality; the rest of the period is still billed."""
    assert PriceBook().billable_tokens(UsageRecord(Modality.LLM, MODEL, tokens_in=None, tokens_out=7)) == 7
    assert PriceBook().billable_tokens(UsageRecord(Modality.TTS, MODEL, chars=None)) == 0
    record = UsageRecord(Modality.LLM, MODEL, tokens_in=7, tokens_out=None, cached_tokens=None)
    assert PriceBook().usage_cost_usd(record) == PriceBook().llm_cost_usd(MODEL, 7, 0)


@pytest.mark.parametrize("value", [*BAD.values(), None], ids=[*BAD, "missing"])
def test_a_book_is_not_opened_on_a_damaged_rate(value):
    for field in ("usd_brl_rate", "audio_multiplier"):
        with refuses(field):
            PriceBook(**{field: value})
        with refuses(field):
            PriceBook.from_mapping({field: value})
    book = PriceBook()
    book.audio_multiplier = value
    with refuses("audio_multiplier"):
        book.billable_tokens(UsageRecord(Modality.TTS, MODEL, chars=10))


@bad
def test_a_damaged_rate_is_named_when_the_book_is_opened(value):
    for part in ("input", "output", "cached_input"):
        with refuses(f"llm {MODEL} {part}"):
            PriceBook.from_mapping({"llm": {MODEL: {"input": 1.0, "output": 1.0, part: value}}})
    for kind in ("embedding", "stt", "tts"):
        with refuses(f"{kind} {MODEL} rate"):
            PriceBook.from_mapping({kind: {MODEL: value}})


def test_a_book_may_leave_a_rate_out_and_say_more_than_rates():
    book = PriceBook.from_mapping({"llm": {MODEL: {"input": 1.0, "output": 2.0, "cached_input": None,
                                                   "note": "from the price page"}},
                                   "embedding": {"_default": None}, "tts": None})
    assert book.llm_cost_usd(MODEL, 1_000_000, 1_000_000, cached_tokens=5) == 3.0
    assert book.embedding_cost_usd("local:any", 10) == 0.0
